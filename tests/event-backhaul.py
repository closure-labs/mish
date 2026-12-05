"""Run real Mish relays and gateways over an isolated Reticulum TCP link."""

import argparse
import base64
from contextlib import ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
import runpy
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import uuid

from coincurve import PrivateKey
from websockets.exceptions import ConnectionClosed, InvalidStatus


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/mish-event"))
from gateway import Relay

WIRE = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("event-relay-wire.py"))))
GATEWAY = ROOT / "apps/mish-event/gateway.py"
EVENT = "backhaul-test"
LIVE_SECONDS = 8
ROOM_TAGS = [["t", f"mish:{EVENT}"]]
ROOM_FILTER = {"kinds": [20000], "#t": [f"mish:{EVENT}"]}


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@dataclass
class Site:
    path: Path
    relay_port: int
    instance: str
    processes: ExitStack
    edge_port: int | None = None
    tls: ssl.SSLContext | None = None

    @property
    def relay_url(self):
        # Both connection modes sign the configured WSS URI for NIP-42.
        return f"wss://127.0.0.1:{self.edge_port or self.relay_port}/relay"

    @property
    def relay(self):
        return Relay(self.path / "relay.sock")

    def configure(self, starts, expires, link_port, is_listener):
        self.path.mkdir()
        (self.path / "db").mkdir()
        config = self.path / "relay.toml"
        config.write_text(f'''
[info]
relay_url = "{self.relay_url}"

[network]
address = "127.0.0.1"
port = {self.relay_port}

[database]
data_directory = {json.dumps(str(self.path / 'db'))}

[authorization]
nip42_auth = true
nip42_dms = true

[mish_event]
event_id = "{EVENT}"
starts_at = {starts}
expires_at = {expires}
socket_path = {json.dumps(str(self.relay.socket_path))}
live_window_seconds = {LIVE_SECONDS}
feed_limit = 16
event_limit = 256
bridge_enabled = true
''')
        shared = (
            "[reticulum]\nenable_transport = no\nshare_instance = yes\n"
            f"shared_instance_type = unix\ninstance_name = {self.instance}\n"
            f"rpc_key = {os.urandom(32).hex()}\n[interfaces]\n"
        )
        if is_listener:
            link = ("type = TCPServerInterface\nlisten_ip = 127.0.0.1\n"
                    f"listen_port = {link_port}\n")
        else:
            link = ("type = TCPClientInterface\ntarget_host = 127.0.0.1\n"
                    f"target_port = {link_port}\n")
        for name in ("rnsd", "reticulum"):
            directory = self.path / name
            directory.mkdir()
            data = shared + ("[[Test link]]\nenabled = yes\n" + link if name == "rnsd" else "")
            (directory / "config").write_text(data)
        return subprocess.check_output(
            [sys.executable, GATEWAY, "--make-identity", self.path / "identity"], text=True,
        ).strip()

    def run(self, name, *command, env=None):
        with (self.path / f"{name}.log").open("ab") as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env)
        self.processes.callback(stop, process)
        return process

    def start(self, relay_binary, expires, peer_key):
        (self.path / "gateway.json").write_text(json.dumps({
            "event_id": EVENT,
            "expires_at": expires,
            "relay_socket": str(self.relay.socket_path),
            "state_dir": str(self.path),
            "reticulum_config_dir": str(self.path / "reticulum"),
            "identity_path": str(self.path / "identity"),
            "peer_identity": peer_key,
            "wire_bytes_per_minute": 60000,
            "room_live_seconds": LIVE_SECONDS,
        }))
        self.run("relay", relay_binary, "--config", self.path / "relay.toml")
        self.run("rnsd", sys.executable, "-c", "from RNS.Utilities.rnsd import main; main()",
                 "--config", self.path / "rnsd")

    def bridge(self):
        return self.run("gateway", sys.executable, GATEWAY, "--config", self.path / "gateway.json")

    def connect(self):
        if self.tls is not None:
            return WIRE.open_relay(self.relay_url, self.tls)
        return WIRE.open_relay(f"ws://127.0.0.1:{self.relay_port}", tls=None)

    def status(self):
        try:
            return json.loads((self.path / "status.json").read_text())
        except FileNotFoundError:
            return {}


def wait_for(description, check, seconds=40):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {description}")


def inbox_filter(secret):
    return {"kinds": [1059], "#p": [WIRE.public_key(secret)]}


def private(secret, distinct_byte):
    # Keep the transport check independent of client-side decryption. The relay
    # and both bridges must preserve the signed envelope and opaque body exactly.
    opaque = base64.b64encode(bytes([distinct_byte]) * 640).decode()
    return WIRE.sign(PrivateKey(), 1059, [["p", WIRE.public_key(secret)]], opaque,
                     int(time.time()) - 3600)


def authenticate(client, site, secret):
    WIRE.authenticate(client, site.relay_url, WIRE.challenge(client), secret)


def start_edge(sites, directory):
    certificate = directory / "relay-ca.pem"
    private_key = directory / "relay-key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-noenc", "-days", "1",
        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        "-keyout", private_key, "-out", certificate,
    ], check=True, capture_output=True, timeout=10)
    tls = ssl.create_default_context(cafile=certificate)
    caddy_config = directory / "Caddyfile"
    config = """{
    admin off
    persist_config off
    auto_https off
    ocsp_stapling off
    servers {
        protocols h1 h2
    }
}
"""
    for site in sites:
        site.tls = tls
        config += f"""https://127.0.0.1:{site.edge_port} {{
    bind 127.0.0.1
    tls {json.dumps(str(certificate))} {json.dumps(str(private_key))}
    handle /relay {{
        rewrite * /
        reverse_proxy 127.0.0.1:{site.relay_port}
    }}
}}
"""
    caddy_config.write_text(config)
    edge = sites[0].run(
        "edge", "caddy", "run", "--config", caddy_config, "--adapter", "caddyfile",
        env={**os.environ, "XDG_DATA_HOME": str(directory), "XDG_CONFIG_HOME": str(directory)},
    )

    def listening():
        if edge.poll() is not None:
            raise RuntimeError("Caddy exited before the TLS listeners were ready")
        for site in sites:
            try:
                with socket.create_connection(("127.0.0.1", site.edge_port), timeout=0.5):
                    pass
            except OSError:
                return False
        return True

    wait_for("Caddy TLS listeners", listening, seconds=10)
    return certificate


def exercise(site_a, site_b, bridge_b, clients):
    alice, bob, observer = (PrivateKey(bytes([value]) * 32) for value in (1, 2, 3))
    send_a, send_b, room_a, room_b, inbox_a, inbox_b, stranger = [
        clients.enter_context(site.connect())
        for site in (site_a, site_b, site_a, site_b, site_a, site_b, site_b)
    ]
    for client in (send_a, send_b, room_a, room_b):
        WIRE.challenge(client)
    for client, site, recipient in ((inbox_a, site_a, alice), (inbox_b, site_b, bob)):
        authenticate(client, site, recipient)
        assert WIRE.subscribe(client, "inbox", inbox_filter(recipient)) == []
    nonce = WIRE.challenge(stranger)
    stranger.send(WIRE.compact(["REQ", "unsigned", inbox_filter(bob)]))
    assert WIRE.receive(stranger)[:2] == ["CLOSED", "unsigned"]
    WIRE.authenticate(stranger, site_b.relay_url, nonce, observer)
    assert WIRE.subscribe(stranger, "other-recipient", inbox_filter(bob)) == []
    for client in (room_a, room_b):
        assert WIRE.subscribe(client, "room", ROOM_FILTER) == []

    for sender, author, label in ((send_a, alice, "🏕" * 40), (send_b, bob, "Room from B")):
        event = WIRE.sign(author, 20000, ROOM_TAGS, label)
        WIRE.publish(sender, event)
        for reader in (room_a, room_b):
            assert WIRE.receive(reader) == ["EVENT", "room", event]

    a_to_b, b_to_a = private(bob, 1), private(alice, 2)
    for sender, reader, event in ((send_a, inbox_b, a_to_b), (send_b, inbox_a, b_to_a)):
        WIRE.publish(sender, event)
        assert WIRE.receive(reader) == ["EVENT", "inbox", event]
    WIRE.assert_idle(stranger)
    print("Passed signed room and private gift-wrap delivery in both directions", flush=True)

    wait_for("initial peer acknowledgments", lambda: all(
        site.status().get("queue_size") == 0
        and site.status().get("counters_since_start", {}).get("peer_receipt_accepted") == 2
        for site in (site_a, site_b)
    ))
    for site in (site_a, site_b):
        transfers = site.status()["peer_transfers_since_start"]
        latency = transfers["receipt_latency_ms"]
        assert transfers["attempts"] >= 2
        if transfers["retries"] == 0:
            assert latency["samples"] == 2
            assert 0 <= latency["min"] <= latency["mean"] <= latency["max"]
    inbox_b.close()
    stop(bridge_b)
    wait_for("remote link disappearance", lambda: site_a.status().get("peer_connected") is False)

    delayed = private(bob, 3)
    stale = WIRE.sign(alice, 20000, ROOM_TAGS, "Room that must expire during the outage")
    WIRE.publish(send_a, delayed)
    WIRE.publish(send_a, stale)
    assert WIRE.receive(room_a) == ["EVENT", "room", stale]
    wait_for("queued DM and expired public event", lambda: (
        site_a.status().get("queue_size") == 1
        and site_a.status().get("counters_since_start", {}).get("room_dropped_expired") == 1
    ))
    assert site_b.relay.request("GET", "/status")["accepted_peer"] == 2
    site_b.bridge()

    wait_for("remote admission and outbound DM acknowledgment", lambda: (
        site_b.relay.request("GET", "/status")["accepted_peer"] == 3
        and site_a.status().get("queue_size") == 0
    ))
    with site_b.connect() as reconnect:
        authenticate(reconnect, site_b, bob)
        assert WIRE.subscribe(reconnect, "room-history", ROOM_FILTER) == []
        history = WIRE.subscribe(reconnect, "reconnected", inbox_filter(bob))
        assert {event["id"]: event for event in history} == {event["id"]: event for event in (a_to_b, delayed)}
        assert len(history) == 2
    for site, totals in ((site_a, (4, 2)), (site_b, (2, 3))):
        status = site.relay.request("GET", "/status")
        assert (status["accepted_local"], status["accepted_peer"]) == totals, status
        assert site.relay.accepted(0) == []
    WIRE.assert_idle(room_b)
    WIRE.assert_idle(stranger)
    print("Passed offline DM recovery, live room expiry, recipient-only replay, and no peer echo", flush=True)


def probe_report(command):
    return json.loads(subprocess.check_output(command, text=True, timeout=20))


def prepare_probe(executable, site, certificate, expires):
    enrollment = site.path / "enrollment.json"
    enrollment.write_text(json.dumps({
        "type": "mish.local-event", "version": 1, "event_id": EVENT,
        "expires_at": expires, "relay": site.relay_url,
    }))
    secret = site.path / "probe.key"
    public_key = probe_report([executable, "keygen", secret])["public_key"]
    command = [executable, "--enrollment", enrollment, "--ca", certificate, "--timeout", "12"]
    return site, command, secret, public_key


def exercise_field_probe(executable, sites, certificate, expires):
    a, b = [prepare_probe(executable, site, certificate, expires) for site in sites]
    run_id = uuid.uuid4().hex
    for sender, receiver in ((a, b), (b, a)):
        _, send, send_key, sender_pub = sender
        destination, receive, receive_key, recipient_pub = receiver
        listener_log = destination.path / "probe-room-listen.log"
        with listener_log.open("wb") as diagnostics:
            listener = subprocess.Popen(
                [*receive, "room-listen", receive_key, run_id, sender_pub],
                stdout=subprocess.PIPE, stderr=diagnostics, text=True,
            )
        destination.processes.callback(stop, listener)
        wait_for("field probe room subscription", lambda: (
            listener.poll() is not None or "Room subscription ready." in listener_log.read_text()
        ), seconds=8)
        assert listener.poll() is None, listener_log.read_text()

        sent = probe_report([*send, "room-send", send_key, run_id])
        stdout, _ = listener.communicate(timeout=15)
        assert listener.returncode == 0, listener_log.read_text()
        assert json.loads(stdout)["nostr_event_id"] == sent["nostr_event_id"]

        # Wait for peer admission before the receiving client's first inbox session.
        received_before = destination.relay.request("GET", "/status")["accepted_peer"]
        sent = probe_report([*send, "dm-send", send_key, run_id, recipient_pub])
        event_id = sent["nostr_event_id"]
        wait_for("field probe offline DM peer admission", lambda: (
            destination.relay.request("GET", "/status")["accepted_peer"] > received_before
        ), seconds=12)
        received = probe_report([*receive, "dm-recv", receive_key, run_id, sender_pub, event_id])
        assert received["nostr_event_id"] == event_id
    print("Passed packaged field probe with WSS, signed rooms and offline encrypted DMs in both directions",
          flush=True)


def check_expiry(sites, expires, clients):
    readers = [clients.enter_context(site.connect()) for site in sites]
    for reader in readers:
        WIRE.challenge(reader)
        assert WIRE.subscribe(reader, "room", ROOM_FILTER) == []
    wait_for(
        "gateway expiry", lambda: all(site.status().get("expired") for site in sites),
        seconds=max(5, expires - time.time() + 5),
    )
    for reader in readers:
        try:
            WIRE.receive(reader)
        except ConnectionClosed:
            continue
        raise AssertionError("event WebSocket remained usable after expiry")
    for site in sites:
        try:
            with site.connect():
                raise AssertionError("event relay accepted a connection after expiry")
        except InvalidStatus as error:
            assert error.response.status_code == 410, error
    print("Passed joint gateway and relay expiry", flush=True)


def run(relay_binary, seconds, field_probe=None):
    with TemporaryDirectory(prefix="mish-pair-") as directory, ExitStack() as processes:
        directory = Path(directory)
        now = int(time.time())
        expires = now + seconds
        # Bind all ephemeral ports at once so they cannot collide.
        with ExitStack() as sockets:
            listeners = [sockets.enter_context(socket.socket()) for _ in range(5 if field_probe else 3)]
            for listener in listeners:
                listener.bind(("127.0.0.1", 0))
            port_a, port_b, link_port, *edge_ports = [listener.getsockname()[1] for listener in listeners]
        sites = [Site(directory / label, port, f"mish-{uuid.uuid4().hex[:10]}", processes)
                 for label, port in (("a", port_a), ("b", port_b))]
        a, b = sites
        for site, port in zip(sites, edge_ports):
            site.edge_port = port
        try:
            key_a = a.configure(now - 1, expires, link_port, is_listener=True)
            key_b = b.configure(now - 1, expires, link_port, is_listener=False)
            a.start(relay_binary, expires, key_b)
            b.start(relay_binary, expires, key_a)
            wait_for("relay sockets", lambda: all(site.relay.socket_path.exists() for site in sites))
            time.sleep(1)  # Let both RNS daemons establish their shared sockets.
            if field_probe:
                certificate = start_edge(sites, directory)
            a.bridge()
            bridge_b = b.bridge()
            wait_for("authenticated Reticulum link", lambda: all(site.status().get("peer_connected") for site in sites))
            with ExitStack() as clients:
                exercise(a, b, bridge_b, clients)
            if field_probe:
                exercise_field_probe(field_probe, sites, certificate, expires)
            with ExitStack() as clients:
                check_expiry(sites, expires, clients)
        except Exception:
            for site in sites:
                print(f"{site.path.name}: {site.status()}", file=sys.stderr)
                for log in sorted(site.path.glob("*.log")):
                    print(f"{log.name}:\n{log.read_text(errors='replace')[-4000:]}", file=sys.stderr)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("relay", type=Path, help="path to the built nostr-rs-relay binary")
    parser.add_argument("--seconds", type=int, default=100, help="event window for the exercise")
    parser.add_argument("--field-probe", type=Path,
                        help="test the packaged probe over Caddy WSS (requires caddy and openssl on PATH)")
    args = parser.parse_args()
    run(args.relay.resolve(strict=True), args.seconds,
        args.field_probe.resolve(strict=True) if args.field_probe else None)
