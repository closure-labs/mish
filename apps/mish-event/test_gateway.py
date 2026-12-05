"""Gateway state and optional two-daemon Reticulum loopback qualification."""

from dataclasses import replace
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit
import uuid

from gateway import (
    MAX_EVENT_BYTES,
    Outbox,
    PRIVATE_KIND,
    PUBLIC_KIND,
    Settings,
    pack_event,
    unpack_event,
)


def example(number, kind, created_at=None):
    return {
        "id": f"{number:064x}", "kind": kind, "content": "opaque text 🏕",
        "created_at": int(time.time()) if created_at is None else created_at,
    }


def feed_entry(cursor, event, accepted_at):
    return {"cursor": cursor, "event": event, "accepted_at": accepted_at}


class OutboxTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.settings = Settings(
            event_id="local-event", expires_at=600, relay_socket=self.path / "relay",
            state_dir=self.path, reticulum_config_dir=self.path, identity_path=self.path / "identity",
            peer_identity=b"x" * 16, queue_events=1, room_live_seconds=10,
        )
        self.outbox = Outbox(self.settings)
        self.addCleanup(self.outbox.db.close)

    def test_full_queue_holds_dm_feed_cursor(self):
        self.assertEqual(self.outbox.append(feed_entry(1, example(1, PRIVATE_KIND), 100), 100),
                         "queued")
        self.assertEqual(self.outbox.append(feed_entry(2, example(2, PUBLIC_KIND), 100), 100),
                         "room_dropped_congested")
        self.assertEqual(self.outbox.append(feed_entry(3, example(3, PRIVATE_KIND), 100), 100),
                         "blocked")
        self.assertEqual(self.outbox.cursor, 2)
        self.assertEqual(self.outbox.remove(example(1, PRIVATE_KIND)["id"]), 1)
        self.assertEqual(self.outbox.append(feed_entry(3, example(3, PRIVATE_KIND), 100), 100),
                         "queued")

    def test_room_expiry_dm_backoff_and_restart(self):
        self.assertEqual(self.outbox.append(feed_entry(1, example(1, PUBLIC_KIND), 100), 110),
                         "room_dropped_expired")
        self.outbox.append(feed_entry(2, example(2, PRIVATE_KIND), 100), 110)
        self.outbox.attempted(self.outbox.due(110), 110)
        restored = Outbox(self.settings)
        self.addCleanup(restored.db.close)
        self.assertEqual(restored.cursor, 2)
        self.assertIsNone(restored.due(117))
        self.assertEqual(restored.due(118).attempts, 1)
        self.assertEqual(restored.expire(600), (0, 1))
        self.assertEqual(restored.size, 0)

    def test_wire_preserves_event_and_rejects_other_event_scope(self):
        event = example(1, PUBLIC_KIND)
        self.outbox.append(feed_entry(1, event, 100), 100)
        wire = pack_event(self.settings.scope, self.outbox.due(100))
        self.assertEqual(unpack_event(self.settings, wire, 109), (event["id"], event, False))
        self.assertEqual(unpack_event(self.settings, wire, 110), (event["id"], event, True))
        with self.assertRaises(ValueError):
            unpack_event(replace(self.settings, event_id="other-site"), wire, 109)
        with self.assertRaises(ValueError):
            unpack_event(self.settings, wire + b"!" * MAX_EVENT_BYTES, 109)

    def test_room_cannot_extend_its_live_window_by_waiting_for_acceptance(self):
        event = example(1, PUBLIC_KIND, created_at=95)
        self.assertEqual(self.outbox.append(feed_entry(1, event, 100), 100), "queued")
        wire = pack_event(self.settings.scope, self.outbox.due(100))
        self.assertEqual(unpack_event(self.settings, wire, 105), (event["id"], event, True))
        self.assertIsNone(self.outbox.due(105))


class RelayHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, value):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parameters = parse_qs(urlsplit(self.path).query)
        after = int(parameters["after"][0])
        limit = int(parameters["limit"][0])
        with self.server.lock:
            rows = [row for row in self.server.feed if row["cursor"] > after][:limit]
        self.reply({"events": rows, "next_cursor": rows[-1]["cursor"] if rows else after})

    def do_POST(self):
        value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            if self.path == "/ack":
                self.server.feed = [row for row in self.server.feed if row["cursor"] > value["cursor"]]
                result = {"status": "ok"}
            elif self.path == "/ingest":
                event = value["event"]
                if event["id"] in self.server.ingested:
                    result = {"status": "duplicate"}
                else:
                    self.server.ingested[event["id"]] = event
                    result = {"status": "accepted"}
            else:
                self.send_error(404)
                return
        self.reply(result)


class SimulatedRelay(socketserver.UnixStreamServer):
    def __init__(self, address):
        super().__init__(str(address), RelayHandler)
        self.lock = threading.Lock()
        self.feed = []
        self.cursor = 0
        self.ingested = {}

    def accept_local(self, event, accepted_at=None):
        with self.lock:
            self.cursor += 1
            self.feed.append(feed_entry(self.cursor, event, accepted_at or int(time.time())))


@unittest.skipUnless(os.getenv("MISH_TEST_RETICULUM") == "1", "requires RNS and loopback sockets")
class ReticulumSimulation(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="mish-route-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.processes = []
        self.addCleanup(self.clean_processes)
        self.port = self._reserve_port()
        self.site_ids = uuid.uuid4().hex[:10]
        self.expires_at = int(time.time()) + 180
        self.sites = [self.path / label for label in ("site-a", "site-b")]
        self.relays = []
        for site in self.sites:
            site.mkdir()
            relay = SimulatedRelay(site / "relay.sock")
            threading.Thread(target=relay.serve_forever, daemon=True).start()
            self.addCleanup(relay.server_close)
            self.addCleanup(relay.shutdown)
            self.relays.append(relay)
        identities = [self.make_identity(site) for site in self.sites]
        for index, site in enumerate(self.sites):
            self.configure(index, site, identities[1 - index])

    def _reserve_port(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def make_identity(self, site):
        gateway = Path(__file__).with_name("gateway.py")
        return subprocess.check_output(
            [sys.executable, str(gateway), "--make-identity", str(site / "identity")], text=True
        ).strip()

    def configure(self, index, site, peer_identity):
        rpc_key = os.urandom(32).hex()
        common = (
            "[reticulum]\nenable_transport = no\nshare_instance = yes\n"
            f"shared_instance_type = unix\ninstance_name = mish-test-{self.site_ids}-{index}\n"
            f"rpc_key = {rpc_key}\n"
            "[interfaces]\n"
        )
        if index == 0:
            tcp = (
                "[[test link]]\ntype = TCPServerInterface\nenabled = yes\n"
                f"listen_ip = 127.0.0.1\nlisten_port = {self.port}\n"
            )
        else:
            tcp = (
                "[[test link]]\ntype = TCPClientInterface\nenabled = yes\n"
                f"target_host = 127.0.0.1\ntarget_port = {self.port}\n"
            )
        for name, contents in (("daemon", common + tcp), ("app", common)):
            directory = site / name
            directory.mkdir()
            (directory / "config").write_text(contents)
        (site / "gateway.json").write_text(json.dumps({
            "event_id": "local-event",
            "expires_at": self.expires_at,
            "relay_socket": str(site / "relay.sock"),
            "state_dir": str(site),
            "reticulum_config_dir": str(site / "app"),
            "identity_path": str(site / "identity"),
            "peer_identity": peer_identity,
            "wire_bytes_per_minute": 60000,
            "room_live_seconds": 5,
            "queue_events": 2,
        }))

    def spawn(self, site, logfile, *command):
        with (site / logfile).open("ab") as output:
            process = subprocess.Popen([sys.executable, *command], stdout=output,
                                       stderr=subprocess.STDOUT)
        self.processes.append(process)
        return process

    def start_daemon(self, index):
        site = self.sites[index]
        self.spawn(site, "daemon.log", "-c", "from RNS.Utilities.rnsd import main; main()",
                   "--config", str(site / "daemon"))

    def start_app(self, index):
        site = self.sites[index]
        gateway = Path(__file__).with_name("gateway.py")
        return self.spawn(site, "app.log", str(gateway), "--config", str(site / "gateway.json"))

    def status(self, index):
        status = self.sites[index] / "status.json"
        return json.loads(status.read_text()) if status.exists() else {}

    def wait_until(self, condition, timeout=45):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            if condition():
                return
            time.sleep(0.2)
        report = []
        for index, site in enumerate(self.sites):
            report.append(str(self.status(index)))
            report.extend(file.read_text()[-4000:] for file in sorted(site.glob("*.log")))
        self.fail("gateway qualification condition did not converge\n" + "\n".join(report))

    def clean_processes(self):
        for process in self.processes[::-1]:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)

    def test_bidirectional_transfer_and_offline_recovery(self):
        self.start_daemon(0)
        self.start_daemon(1)
        time.sleep(1)
        self.start_app(0)
        peer = self.start_app(1)
        self.wait_until(lambda: all(self.status(index).get("peer_connected") for index in (0, 1)))

        private = example(1, PRIVATE_KIND)
        public = example(2, PUBLIC_KIND)
        self.relays[0].accept_local(private)
        self.relays[1].accept_local(public)
        self.wait_until(lambda: public["id"] in self.relays[0].ingested
                        and private["id"] in self.relays[1].ingested)
        self.assertEqual(self.relays[0].ingested, {public["id"]: public})
        self.assertEqual(self.relays[1].ingested, {private["id"]: private})
        self.wait_until(lambda: all(self.status(index).get("queue_size") == 0 for index in (0, 1)))

        peer.terminate()
        peer.wait(timeout=5)
        self.wait_until(lambda: self.status(0).get("peer_connected") is False)
        delayed = example(3, PRIVATE_KIND)
        expired = example(4, PUBLIC_KIND)
        self.relays[0].accept_local(delayed)
        self.relays[0].accept_local(expired, accepted_at=int(time.time()) - 6)
        self.wait_until(lambda: self.status(0).get("queue_size") == 1
                        and self.status(0).get("feed_cursor") == 3)
        self.start_app(1)
        self.wait_until(lambda: delayed["id"] in self.relays[1].ingested)
        self.assertNotIn(expired["id"], self.relays[1].ingested)
        self.wait_until(lambda: self.status(0).get("queue_size") == 0)
        self.assertEqual(self.status(0)["counters_since_start"].get("peer_receipt_accepted"), 2)


if __name__ == "__main__":
    unittest.main()
