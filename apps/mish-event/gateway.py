"""Move accepted Mish event traffic through one authenticated Reticulum link."""

import argparse
from collections import Counter, deque
from dataclasses import dataclass
import hashlib
import http.client
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import struct
import threading
import time


PUBLIC_KIND = 20000
PRIVATE_KIND = 1059
MAX_EVENT_BYTES = 4096
RESOURCE_HEADER = struct.Struct("!4s32sQ")
RESOURCE_VERSION = b"MSH1"
MAX_RESOURCE_BYTES = RESOURCE_HEADER.size + MAX_EVENT_BYTES
MAX_FEED_BATCH = 8
MAX_HTTP_BYTES = MAX_FEED_BATCH * (MAX_EVENT_BYTES + 512)
EVENT_ID = re.compile(r"[0-9a-f]{64}")
PEER_ID = re.compile(r"[0-9a-f]{32}")
READY = b"mish-v1:ready"
CONFIRM = b"mish-v1:confirm"
ACK = b"mish-v1:ack:"
RESULT_CODES = {
    b"a": "accepted",
    b"d": "duplicate",
    b"r": "rejected",
    b"t": "retry",
}
RESULT_BYTES = {value: key for key, value in RESULT_CODES.items()}


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


@dataclass(frozen=True)
class Settings:
    event_id: str
    expires_at: int
    relay_socket: Path
    state_dir: Path
    reticulum_config_dir: Path
    identity_path: Path
    peer_identity: bytes
    queue_events: int = 128
    room_live_seconds: int = 60
    wire_bytes_per_minute: int = 4096
    resource_timeout_seconds: int = 35

    @classmethod
    def load(cls, path):
        raw = json.loads(path.read_text())
        for key in ("relay_socket", "state_dir", "reticulum_config_dir", "identity_path"):
            raw[key] = Path(raw[key])
            if not raw[key].is_absolute():
                raise ValueError(f"{key} must be absolute")
        if not isinstance(raw["event_id"], str) or not 1 <= len(raw["event_id"]) <= 128:
            raise ValueError("event_id must be a nonempty event identifier")
        if type(raw["expires_at"]) is not int or raw["expires_at"] <= 0:
            raise ValueError("expires_at must be a Unix timestamp")
        if not PEER_ID.fullmatch(raw["peer_identity"]):
            raise ValueError("peer_identity must be a lowercase Reticulum identity hash")
        raw["peer_identity"] = bytes.fromhex(raw["peer_identity"])
        settings = cls(**raw)
        for key, minimum, maximum in (
            ("queue_events", 1, 512),
            ("room_live_seconds", 5, 300),
            ("wire_bytes_per_minute", 1024, 60000),
            ("resource_timeout_seconds", 5, 120),
        ):
            value = getattr(settings, key)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{key} must be between {minimum} and {maximum}")
        return settings

    @property
    def scope(self):
        return hashlib.sha256(compact_json([self.event_id, self.expires_at])).hexdigest()


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, address):
        super().__init__("localhost", timeout=2)
        self.address = address

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(os.fspath(self.address))


class Relay:
    def __init__(self, socket_path):
        self.socket_path = socket_path

    def request(self, method, path, payload=None):
        connection = UnixHTTP(self.socket_path)
        try:
            body = compact_json(payload) if payload is not None else None
            connection.request(method, path, body, {"Content-Type": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise OSError(f"relay HTTP status {response.status}")
            data = response.read(MAX_HTTP_BYTES + 1)
            if len(data) > MAX_HTTP_BYTES:
                raise OSError("relay response exceeded bridge limit")
            return json.loads(data)
        finally:
            connection.close()

    def accepted(self, cursor):
        return self.request("GET", f"/accepted?after={cursor}&limit={MAX_FEED_BATCH}")["events"]

    def ack(self, cursor):
        return self.request("POST", "/ack", {"cursor": cursor})["status"]

    def ingest(self, event):
        return self.request("POST", "/ingest", {"event": event})


def event_fields(event):
    if not isinstance(event, dict):
        raise ValueError("event must be an object")
    event_id = event.get("id")
    kind = event.get("kind")
    created_at = event.get("created_at")
    if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
        raise ValueError("invalid event ID")
    if type(kind) is not int or kind not in (PUBLIC_KIND, PRIVATE_KIND):
        raise ValueError("unsupported event kind")
    if type(created_at) is not int or created_at < 0:
        raise ValueError("invalid event timestamp")
    return event_id, kind, created_at


@dataclass(frozen=True)
class Outbound:
    event_id: str
    accepted_at: int
    body: bytes
    deadline: int
    attempts: int


class Outbox:
    def __init__(self, settings):
        self.settings = settings
        self.db = sqlite3.connect(settings.state_dir / "gateway.sqlite3")
        self.db.executescript(
            """
            PRAGMA journal_mode=DELETE;
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS metadata (
                scope TEXT NOT NULL, cursor INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending (
                cursor INTEGER NOT NULL UNIQUE,
                event_id TEXT PRIMARY KEY,
                kind INTEGER NOT NULL,
                accepted_at INTEGER NOT NULL,
                body BLOB NOT NULL,
                deadline INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_at INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        scope = self.db.execute("SELECT scope FROM metadata").fetchone()
        with self.db:
            if scope is None:
                self.db.execute("INSERT INTO metadata VALUES (?, 0)", (settings.scope,))
            elif scope[0] != settings.scope:
                raise ValueError("gateway state belongs to a different event; reset the event first")

    @property
    def cursor(self):
        return self.db.execute("SELECT cursor FROM metadata").fetchone()[0]

    @property
    def size(self):
        return self.db.execute("SELECT count(*) FROM pending").fetchone()[0]

    def append(self, row, now):
        cursor = row["cursor"]
        accepted_at = row["accepted_at"]
        event = row["event"]
        if (type(cursor) is not int or cursor <= self.cursor
                or type(accepted_at) is not int or accepted_at < 0):
            raise ValueError("invalid relay acceptance record")
        event_id, kind, created_at = event_fields(event)
        body = compact_json(event)
        if len(body) > MAX_EVENT_BYTES:
            raise ValueError("relay acceptance record exceeded the event size limit")

        deadline = self.settings.expires_at
        if kind == PUBLIC_KIND:
            deadline = min(deadline, min(accepted_at, created_at) + self.settings.room_live_seconds)
        with self.db:
            existing = self.db.execute(
                "SELECT 1 FROM pending WHERE event_id = ?", (event_id,)
            ).fetchone()
            if existing is not None:
                result = "feed_duplicates"
            elif deadline <= now:
                result = "room_dropped_expired" if kind == PUBLIC_KIND else "dm_expired"
            elif self.size >= self.settings.queue_events:
                if kind == PRIVATE_KIND:
                    return "blocked"
                result = "room_dropped_congested"
            else:
                self.db.execute(
                    """INSERT INTO pending (cursor, event_id, kind, accepted_at, body, deadline)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (cursor, event_id, kind, accepted_at, body, deadline),
                )
                result = "queued"
            self.db.execute("UPDATE metadata SET cursor = ?", (cursor,))
        return result

    def due(self, now):
        row = self.db.execute(
            """SELECT event_id, accepted_at, body, deadline, attempts FROM pending
               WHERE next_at <= ? AND deadline > ? ORDER BY cursor LIMIT 1""",
            (now, now),
        ).fetchone()
        return Outbound(*row) if row is not None else None

    def attempted(self, event, now):
        delay = min(120, 8 * 2 ** min(event.attempts, 4))
        with self.db:
            self.db.execute(
                "UPDATE pending SET attempts = attempts + 1, next_at = ? WHERE event_id = ?",
                (now + delay, event.event_id),
            )

    def remove(self, event_id):
        with self.db:
            return self.db.execute("DELETE FROM pending WHERE event_id = ?", (event_id,)).rowcount

    def expire(self, now):
        with self.db:
            public = self.db.execute(
                "DELETE FROM pending WHERE kind = ? AND deadline <= ?", (PUBLIC_KIND, now)
            ).rowcount
            private = self.db.execute(
                "DELETE FROM pending WHERE kind = ? AND deadline <= ?", (PRIVATE_KIND, now)
            ).rowcount
        return public, private


def pack_event(scope, item):
    return RESOURCE_HEADER.pack(RESOURCE_VERSION, bytes.fromhex(scope), item.accepted_at) + item.body


def unpack_event(settings, payload, now):
    if not RESOURCE_HEADER.size < len(payload) <= MAX_RESOURCE_BYTES:
        raise ValueError("invalid resource size")
    version, scope, accepted_at = RESOURCE_HEADER.unpack_from(payload)
    if version != RESOURCE_VERSION or scope.hex() != settings.scope:
        raise ValueError("invalid event envelope")
    if accepted_at > now + 5:
        raise ValueError("peer clock is ahead")
    event = json.loads(payload[RESOURCE_HEADER.size:])
    event_id, kind, created_at = event_fields(event)
    expired = now >= settings.expires_at or (
        kind == PUBLIC_KIND and now >= min(accepted_at, created_at) + settings.room_live_seconds
    )
    return event_id, event, expired


@dataclass
class ReceiptLatency:
    samples: int = 0
    total_ns: int = 0
    last_ns: int | None = None
    min_ns: int | None = None
    max_ns: int | None = None

    def record(self, elapsed_ns):
        self.samples += 1
        self.total_ns += elapsed_ns
        self.last_ns = elapsed_ns
        self.min_ns = elapsed_ns if self.min_ns is None else min(self.min_ns, elapsed_ns)
        self.max_ns = elapsed_ns if self.max_ns is None else max(self.max_ns, elapsed_ns)

    def milliseconds(self):
        values = {
            "last": self.last_ns,
            "min": self.min_ns,
            "max": self.max_ns,
            "mean": self.total_ns / self.samples if self.samples else None,
        }
        milliseconds = {
            key: round(value / 1_000_000, 2) if value is not None else None
            for key, value in values.items()
        }
        return {"samples": self.samples, **milliseconds}


class ReticulumLink:
    """One link, authenticated on both sides, with one Resource in each direction."""

    def __init__(self, rns, settings, identity):
        if identity.hash == settings.peer_identity:
            raise ValueError("approved peer must be a different gateway")
        self.rns = rns
        self.settings = settings
        self.identity = identity
        self.initiator = identity.hash < settings.peer_identity
        self.aspects = ("event", settings.scope)
        self.destination = rns.Destination(identity, rns.Destination.IN, rns.Destination.SINGLE,
                                           "mish", *self.aspects)
        self.destination.accepts_links(not self.initiator)
        self.destination.set_link_established_callback(self.incoming_link)
        # The destination address uses the peer's identity hash, before any announce is trusted.
        self.peer_destination = rns.Destination.hash(settings.peer_identity, "mish", *self.aspects)
        self.lock = threading.RLock()
        self.link = None
        self.authenticated = False
        self.ready = False
        self.connect_at = 0.0
        self.announce_at = 0.0
        self.handshake_at = 0.0
        self.link_deadline = 0.0
        self.send_at = 0.0
        self.receive_at = 0.0
        self.incoming_hash = None
        self.incoming_resource = None
        self.incoming_deadline = 0.0
        self.incoming = deque(maxlen=1)
        self.receipts = deque(maxlen=1)
        self.outgoing = None
        self.receipt_deadline = 0.0
        self.attempt_started_ns = None
        self.event_id = None
        self.rejected_resources = 0
        self.rejected_links = 0
        self.transfers = Counter(attempts=0, retries=0, ack_timeouts=0,
                                 resource_failures=0, link_interruptions=0)
        self.receipt_latency = ReceiptLatency()

    def _configure_link(self, link):
        link.set_link_closed_callback(self.closed)
        link.set_packet_callback(lambda data, _packet: self.packet_received(link, data))
        link.set_resource_callback(lambda advert: self.resource_allowed(link, advert))
        link.set_resource_started_callback(lambda resource: self.resource_started(link, resource))
        link.set_resource_concluded_callback(lambda resource: self.resource_received(link, resource))
        link.set_resource_strategy(self.rns.Link.ACCEPT_APP)

    def _packet(self, link, data):
        self.rns.Packet(link, data, create_receipt=False).send()

    def incoming_link(self, link):
        with self.lock:
            if self.initiator or self.link is not None:
                self.rejected_links += 1
                link.teardown()
                return
            self.link = link
            self.link_deadline = time.monotonic() + 45
            self._configure_link(link)
            link.set_remote_identified_callback(self.identified)

    def outgoing_link(self, link):
        with self.lock:
            if link is not self.link:
                link.teardown()
                return
            # Link establishment already proved ownership of the pinned destination identity.
            self.authenticated = True
            self._configure_link(link)
            link.identify(self.identity)
            self.handshake_at = time.monotonic() + 5

    def identified(self, link, identity):
        with self.lock:
            if link is not self.link or identity.hash != self.settings.peer_identity:
                self.rejected_links += 1
                link.teardown()
                return
            self.authenticated = True
            self._packet(link, READY)
            self.handshake_at = time.monotonic() + 5

    def closed(self, link):
        with self.lock:
            if link is self.link:
                if self.event_id is not None:
                    self.transfers["link_interruptions"] += 1
                self.link = None
                self.authenticated = False
                self.ready = False
                self.incoming_hash = None
                self.incoming_resource = None
                self.outgoing = None
                self.event_id = None

    def packet_received(self, link, data):
        with self.lock:
            if link is not self.link or not self.authenticated:
                return
            if data == READY and self.initiator:
                self.ready = True
                self._packet(link, CONFIRM)
            elif data == CONFIRM and not self.initiator:
                self.ready = True
            elif len(data) == len(ACK) + 33 and data.startswith(ACK):
                state = RESULT_CODES.get(data[-1:])
                event_id = data[len(ACK):-1].hex()
                if self.event_id == event_id and state is not None:
                    if state in ("accepted", "duplicate") and self.attempt_started_ns is not None:
                        self.receipt_latency.record(time.monotonic_ns() - self.attempt_started_ns)
                    self.receipts.append((event_id, state))
                    self.event_id = None
                    self.outgoing = None

    def resource_allowed(self, link, advertisement):
        with self.lock:
            now = time.monotonic()
            if (
                link is not self.link or not self.authenticated or time.time() >= self.settings.expires_at
                or self.incoming_hash is not None or self.incoming
                or now < self.receive_at or advertisement.is_compressed() or advertisement.has_metadata()
                or advertisement.get_segments() != 1
                or not 0 < advertisement.get_data_size() <= MAX_RESOURCE_BYTES
                or not 0 < advertisement.get_transfer_size() <= MAX_RESOURCE_BYTES + 64
            ):
                self.rejected_resources += 1
                return False
            self.incoming_hash = advertisement.get_hash()
            self.incoming_deadline = now + self.settings.resource_timeout_seconds
            self.receive_at = now + self._spacing(advertisement.get_data_size())
            return True

    def resource_started(self, link, resource):
        with self.lock:
            if link is self.link and resource.get_hash() == self.incoming_hash:
                self.incoming_resource = resource

    def resource_received(self, link, resource):
        with self.lock:
            if link is not self.link or resource.get_hash() != self.incoming_hash:
                return
            self.incoming_hash = None
            self.incoming_resource = None
            if resource.status == self.rns.Resource.COMPLETE:
                payload = resource.data.read(MAX_RESOURCE_BYTES + 1)
                if len(payload) <= MAX_RESOURCE_BYTES:
                    self.incoming.append((link, payload))
                else:
                    self.rejected_resources += 1

    def _spacing(self, payload_bytes):
        return (payload_bytes + 256) * 60 / self.settings.wire_bytes_per_minute

    def can_send(self, now):
        with self.lock:
            return self.ready and self.event_id is None and now >= self.send_at

    def send(self, event_id, payload, now, deadline, *, retry=False):
        with self.lock:
            if not self.can_send(now) or len(payload) > MAX_RESOURCE_BYTES:
                return
            self.send_at = now + self._spacing(len(payload))
            self.receipt_deadline = min(now + self.settings.resource_timeout_seconds, deadline)
            self.event_id = event_id
            self.outgoing = self.rns.Resource(
                payload, self.link, advertise=False, auto_compress=False,
                timeout=self.settings.resource_timeout_seconds, callback=self.sent,
            )
            # ACKs name only the event. A retry cannot distinguish its own
            # receipt from a delayed ACK for the previous attempt.
            self.attempt_started_ns = None if retry else time.monotonic_ns()
            self.transfers["attempts"] += 1
            self.transfers["retries"] += int(retry)
            self.outgoing.advertise()

    def sent(self, resource):
        with self.lock:
            if resource is self.outgoing and resource.status != self.rns.Resource.COMPLETE:
                self.transfers["resource_failures"] += 1
                self.outgoing = None
                self.event_id = None

    def acknowledge(self, link, event_id, outcome):
        with self.lock:
            if link is self.link and self.authenticated:
                self._packet(link, ACK + bytes.fromhex(event_id) + RESULT_BYTES[outcome])

    def receive(self):
        with self.lock:
            return self.incoming.popleft() if self.incoming else None

    def receipt(self):
        with self.lock:
            return self.receipts.popleft() if self.receipts else None

    def status(self):
        with self.lock:
            return {
                "peer_connected": self.ready,
                "peer_rejected_resources": self.rejected_resources,
                "peer_rejected_links": self.rejected_links,
                "peer_transfers_since_start": {
                    **self.transfers,
                    "receipt_latency_ms": self.receipt_latency.milliseconds(),
                },
            }

    def tick(self, now):
        with self.lock:
            if self.event_id is not None and now >= self.receipt_deadline:
                self.transfers["ack_timeouts"] += 1
                resource = self.outgoing
                self.outgoing = None
                self.event_id = None
                if resource is not None:
                    resource.cancel()
            if self.incoming_hash is not None and now >= self.incoming_deadline:
                if self.incoming_resource is not None:
                    self.incoming_resource.cancel()
                self.incoming_hash = None
                self.incoming_resource = None
            if self.link is not None:
                if not self.ready and now >= self.link_deadline:
                    self.stop()
                elif self.authenticated and not self.ready and now >= self.handshake_at:
                    if self.initiator:
                        self.link.identify(self.identity)
                    else:
                        self._packet(self.link, READY)
                    self.handshake_at = now + 5
                return
            if self.initiator and now >= self.connect_at:
                self.connect_at = now + 15
                if not self.rns.Transport.has_path(self.peer_destination):
                    self.rns.Transport.request_path(self.peer_destination)
                    return
                identity = self.rns.Identity.recall(self.peer_destination)
                if identity is None or identity.hash != self.settings.peer_identity:
                    self.rejected_links += 1
                    return
                peer = self.rns.Destination(identity, self.rns.Destination.OUT,
                                            self.rns.Destination.SINGLE, "mish", *self.aspects)
                self.link_deadline = now + 45
                self.link = self.rns.Link(peer, established_callback=self.outgoing_link,
                                          closed_callback=self.closed)
            elif not self.initiator and now >= self.announce_at:
                self.destination.announce()
                self.announce_at = now + 120

    def stop(self):
        with self.lock:
            if self.link is not None:
                self.link.teardown()


class Gateway:
    def __init__(self, settings, relay, transport):
        self.settings = settings
        self.relay = relay
        self.transport = transport
        self.outbox = Outbox(settings)
        self.counters = Counter()
        self.congested = False
        self.relay_available = False
        self.poll_at = 0
        self.last_ack = -1

    def poll_relay(self, now):
        cursor = self.outbox.cursor
        if cursor != self.last_ack:
            if self.relay.ack(cursor) != "ok":
                raise ValueError("unexpected relay acknowledgement")
            self.last_ack = cursor
        for row in self.relay.accepted(cursor):
            result = self.outbox.append(row, now)
            if result == "blocked":
                self.congested = True
                break
            self.counters[result] += 1
        self.congested = self.outbox.size >= self.settings.queue_events

    def ingest(self, incoming, now):
        link, payload = incoming
        try:
            event_id, event, expired = unpack_event(self.settings, payload, now)
        except (ValueError, TypeError, RecursionError):
            self.counters["peer_payload_rejected"] += 1
            return

        if expired:
            self.counters["peer_expired"] += 1
            self.transport.acknowledge(link, event_id, "rejected")
            return
        try:
            result = self.relay.ingest(event)
            state = result["status"]
            if state not in ("accepted", "duplicate", "rejected"):
                raise ValueError("unexpected relay ingest response")
            if state == "rejected" and result.get("retryable") is True:
                state = "retry"
            self.counters[f"peer_ingest_{state}"] += 1
        except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
            self.counters["relay_ingest_unavailable"] += 1
            state = "retry"
        self.transport.acknowledge(link, event_id, state)

    def _expire(self, now):
        public, private = self.outbox.expire(now)
        self.counters["room_dropped_expired"] += public
        self.counters["dm_expired"] += private

    def tick(self, now, monotonic):
        self._expire(now)
        if now >= self.settings.expires_at:
            self.transport.stop()
            return
        self.transport.tick(monotonic)

        receipt = self.transport.receipt()
        if receipt is not None:
            event_id, state = receipt
            self.counters[f"peer_receipt_{state}"] += 1
            if state != "retry":
                self.outbox.remove(event_id)

        incoming = self.transport.receive()
        if incoming is not None:
            self.ingest(incoming, now)

        if monotonic >= self.poll_at:
            self.poll_at = monotonic + 1
            try:
                self.poll_relay(now)
                self.relay_available = True
            except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
                self.relay_available = False
                self.counters["relay_feed_errors"] += 1

        if self.transport.can_send(monotonic):
            event = self.outbox.due(now)
            if event is not None:
                self.outbox.attempted(event, now)
                self.transport.send(event.event_id, pack_event(self.settings.scope, event),
                                    monotonic, monotonic + event.deadline - now,
                                    retry=event.attempts > 0)

    def write_status(self, now):
        status = {
            "event_id": self.settings.event_id,
            "queue_size": self.outbox.size,
            "queue_limit": self.settings.queue_events,
            "feed_cursor": self.outbox.cursor,
            "congested": self.congested,
            "relay_available": self.relay_available,
            **self.transport.status(),
            "expired": now >= self.settings.expires_at,
            "counters_since_start": dict(self.counters),
        }
        path = self.settings.state_dir / "status.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(compact_json(status) + b"\n")
        temporary.replace(path)


def make_identity(rns, path):
    identity = rns.Identity()
    with path.open("xb") as output:
        output.write(identity.get_private_key())
    print(identity.hash.hex())


def load_identity(rns, path):
    if not path.is_file():
        raise ValueError("Reticulum gateway identity must be a regular file")
    key_size = rns.Identity.KEYSIZE // 8
    with path.open("rb") as source:
        private_key = source.read(key_size + 1)
    if len(private_key) != key_size:
        raise ValueError("invalid Reticulum gateway identity size")
    identity = rns.Identity.from_bytes(private_key)
    if identity is None:
        raise ValueError("invalid Reticulum gateway identity")
    return identity


def run(settings, rns):
    if time.time() >= settings.expires_at:
        return
    identity = load_identity(rns, settings.identity_path)
    network = rns.Reticulum(configdir=os.fspath(settings.reticulum_config_dir),
                            require_shared_instance=True, loglevel=rns.LOG_WARNING)
    if not network.is_connected_to_shared_instance:
        raise ValueError("gateway requires the isolated shared Reticulum daemon")
    transport = ReticulumLink(rns, settings, identity)
    bridge = Gateway(settings, Relay(settings.relay_socket), transport)
    stopped = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda _signum, _frame: stopped.set())
    last_status = 0
    try:
        while not stopped.is_set():
            now = int(time.time())
            monotonic = time.monotonic()
            bridge.tick(now, monotonic)
            if now >= settings.expires_at:
                bridge.write_status(now)
                break
            if monotonic >= last_status + 1:
                bridge.write_status(now)
                last_status = monotonic
            stopped.wait(0.25)
    finally:
        transport.stop()
        bridge.outbox.db.close()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group(required=True)
    options.add_argument("--config", type=Path)
    options.add_argument("--make-identity", type=Path)
    options.add_argument("--inspect-identity", type=Path,
                         help="print the public hash of an existing Reticulum gateway identity")
    args = parser.parse_args()
    import RNS

    try:
        if args.make_identity:
            make_identity(RNS, args.make_identity)
        elif args.inspect_identity:
            print(load_identity(RNS, args.inspect_identity).hash.hex())
        else:
            run(Settings.load(args.config), RNS)
    except (OSError, sqlite3.Error, SystemError, ValueError, TypeError, KeyError) as error:
        logging.error("Mish event gateway failed: %s", type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
