"""Probe a local Mish event relay from an attendee's network."""

import argparse
import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import sys
import time
from urllib.parse import urlsplit

from coincurve import PrivateKey, PublicKey, PublicKeyXOnly
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms
from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect


ROOM_KIND = 20000
GIFT_KIND = 1059
EVENT_BYTES = 4096
EVENT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
HEX_ID = re.compile(r"[a-f0-9]{64}")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")


class ProbeError(ValueError):
    pass


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def public_key(secret):
    return secret.public_key_xonly.format().hex()


def event_digest(event):
    fields = (event[name] for name in ("pubkey", "created_at", "kind", "tags", "content"))
    return hashlib.sha256(compact([0, *fields]).encode()).digest()


def make_event(secret, kind, tags, content, created_at=None, *, signed=True):
    event = {
        "pubkey": public_key(secret),
        "created_at": int(time.time()) if created_at is None else created_at,
        "kind": kind,
        "tags": tags,
        "content": content,
    }
    digest = event_digest(event)
    event["id"] = digest.hex()
    if signed:
        event["sig"] = secret.sign_schnorr(digest).hex()
    return event


def verify_event(event, *, signed=True):
    if not (
        isinstance(event, dict)
        and isinstance(event.get("tags"), list)
        and all(isinstance(event.get(name), str) for name in ("pubkey", "id", "content"))
        and all(type(event.get(name)) is int for name in ("created_at", "kind"))
    ):
        raise ProbeError("Invalid Nostr event fields")
    if not HEX_ID.fullmatch(event["pubkey"]) or event["id"] != event_digest(event).hex():
        raise ProbeError("Invalid Nostr event ID")
    if signed:
        try:
            signature = bytes.fromhex(event["sig"])
            signer = PublicKeyXOnly(bytes.fromhex(event["pubkey"]))
            valid = signer.verify(signature, bytes.fromhex(event["id"]))
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise ProbeError("Invalid Nostr event signature")
    elif "sig" in event:
        raise ProbeError("Expected an unsigned NIP-17 rumor")


def nip44_keys(secret, other, nonce):
    # NIP-44 uses the raw ECDH X coordinate. coincurve's ecdh() hashes it.
    shared = PublicKey(b"\x02" + bytes.fromhex(other)).multiply(secret.secret).format()[1:]
    conversation_key = hmac.digest(b"nip44-v2", shared, "sha256")
    keys = HKDFExpand(algorithm=hashes.SHA256(), length=76, info=nonce).derive(conversation_key)
    return keys[:32], keys[32:44], keys[44:]


def nip44_padded_size(size):
    if not 1 <= size <= EVENT_BYTES:
        raise ProbeError("NIP-44 payload exceeds probe limits")
    next_power = 1 << (size - 1).bit_length()
    chunk = max(32, next_power // 8)
    return ((size - 1) // chunk + 1) * chunk


def nip44_cipher(key, nonce, data):
    # At counter zero this gives the IETF state layout. The relay size limit
    # keeps the counter well below the four-byte IETF counter boundary.
    stream = Cipher(algorithms.ChaCha20(key, bytes(4) + nonce), mode=None).encryptor()
    return stream.update(data) + stream.finalize()


def nip44_encrypt(secret, other, message, nonce=None):
    nonce = secrets.token_bytes(32) if nonce is None else nonce
    plaintext = message.encode()
    padding = nip44_padded_size(len(plaintext)) - len(plaintext)
    padded = len(plaintext).to_bytes(2, "big") + plaintext + bytes(padding)
    key, cipher_nonce, mac_key = nip44_keys(secret, other, nonce)
    payload = nonce + nip44_cipher(key, cipher_nonce, padded)
    mac = hmac.digest(mac_key, payload, "sha256")
    return base64.b64encode(b"\x02" + payload + mac).decode("ascii")


def nip44_decrypt(secret, other, payload):
    if not 132 <= len(payload) <= EVENT_BYTES:
        raise ProbeError("NIP-44 payload exceeds probe limits")
    decoded = base64.b64decode(payload, validate=True)
    if len(decoded) < 99 or decoded[0] != 2:
        raise ProbeError("Invalid NIP-44 v2 payload")
    key, cipher_nonce, mac_key = nip44_keys(secret, other, decoded[1:33])
    if not hmac.compare_digest(hmac.digest(mac_key, decoded[1:-32], "sha256"), decoded[-32:]):
        raise ProbeError("Invalid NIP-44 authentication code")
    padded = nip44_cipher(key, cipher_nonce, decoded[33:-32])
    size = int.from_bytes(padded[:2], "big")
    if len(padded) != 2 + nip44_padded_size(size):
        raise ProbeError("Invalid NIP-44 padding")
    return padded[2:2 + size].decode()


def gift_wrap(sender, recipient, text):
    wrapper = PrivateKey()
    tags = [["p", recipient]]
    now = int(time.time())
    rumor = make_event(sender, 14, tags, text, now, signed=False)
    sealed_at = now - secrets.randbelow(2 * 24 * 60 * 60 + 1)
    seal = make_event(sender, 13, [], nip44_encrypt(sender, recipient, compact(rumor)), sealed_at)
    wrapped_at = now - secrets.randbelow(2 * 24 * 60 * 60 + 1)
    gift = make_event(wrapper, GIFT_KIND, tags, nip44_encrypt(wrapper, recipient, compact(seal)), wrapped_at)
    if len(compact(gift).encode()) > EVENT_BYTES:
        raise ProbeError("NIP-17 gift wrap exceeds relay event limit")
    return gift


def unwrap_gift(gift, recipient):
    verify_event(gift)
    tags = [["p", public_key(recipient)]]
    if gift["kind"] != GIFT_KIND or gift["tags"] != tags:
        raise ProbeError("Gift wrap targets a different recipient")
    seal = json.loads(nip44_decrypt(recipient, gift["pubkey"], gift["content"]))
    verify_event(seal)
    if seal["kind"] != 13 or seal["tags"] != []:
        raise ProbeError("Invalid NIP-17 seal")
    rumor = json.loads(nip44_decrypt(recipient, seal["pubkey"], seal["content"]))
    verify_event(rumor, signed=False)
    if rumor["kind"] != 14 or rumor["tags"] != tags or rumor["pubkey"] != seal["pubkey"]:
        raise ProbeError("NIP-17 rumor does not match its seal or recipient")
    return rumor


def make_key(path):
    secret = PrivateKey()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(secret.secret)
    return {"public_key": public_key(secret)}


def read_key(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ProbeError("Use a private probe key file owned by the current user")
        data = source.read(33)
        if len(data) != 32:
            raise ProbeError("Invalid probe key file size")
        return PrivateKey(data)


def read_enrollment(path):
    with path.open("rb") as source:
        payload = source.read(4097)
    if len(payload) > 4096:
        raise ProbeError("Enrollment exceeds 4096 bytes")
    enrollment = json.loads(payload)
    if not isinstance(enrollment, dict) or enrollment.get("type") != "mish.local-event" or (
        type(enrollment.get("version")) is not int or enrollment["version"] != 1
    ):
        raise ProbeError("Expected a Mish Local Event v1 enrollment")
    event_id, url, expiry = (enrollment.get(name) for name in ("event_id", "relay", "expires_at"))
    if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
        raise ProbeError("Invalid event ID in enrollment")
    if type(expiry) is not int or expiry <= time.time():
        raise ProbeError("Invalid or expired event enrollment")
    if not isinstance(url, str) or not url.isascii() or any(ord(character) <= 32 for character in url):
        raise ProbeError("Invalid relay URL in enrollment")
    address = urlsplit(url)
    if (
        address.scheme != "wss" or not address.hostname or address.username is not None
        or address.path != "/relay" or any(character in url for character in "?#\\\x7f")
        or address.port == 0
    ):
        raise ProbeError("Expected a site-local WSS /relay URL in enrollment")
    return event_id, url, expiry


class Relay:
    def __init__(self, url, tls, deadline):
        self.url = url
        self.tls = tls
        self.deadline = deadline

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise ProbeError("Timed out waiting for the relay or remote delivery")
        return left

    @contextmanager
    def session(self):
        with connect(self.url, ssl=self.tls, proxy=None, open_timeout=min(10, self.remaining()),
                     close_timeout=1, max_size=2 * EVENT_BYTES) as ws:
            greeting = self.receive(ws)
            if len(greeting) != 2 or greeting[0] != "AUTH" or not isinstance(greeting[1], str):
                raise ProbeError("Relay did not send a NIP-42 challenge")
            yield ws, greeting[1]

    def receive(self, ws):
        frame = json.loads(ws.recv(timeout=self.remaining()))
        if not isinstance(frame, list) or not frame or not isinstance(frame[0], str):
            raise ProbeError("Relay sent an invalid Nostr frame")
        return frame

    def submit(self, ws, verb, event):
        ws.send(compact([verb, event]))
        reply = self.receive(ws)
        if not (len(reply) == 4 and reply[:2] == ["OK", event["id"]] and reply[2] is True
                and isinstance(reply[3], str)):
            raise ProbeError("Relay rejected authentication" if verb == "AUTH" else "Relay did not accept the event")
        if verb == "EVENT" and reply[3].startswith("duplicate:"):
            raise ProbeError("Relay already saw this event. Choose a new run ID for a fresh trial.")

    def authenticate(self, ws, challenge, secret):
        auth = make_event(secret, 22242, [["relay", self.url], ["challenge", challenge]], "")
        self.submit(ws, "AUTH", auth)

    def history(self, ws, selector):
        ws.send(compact(["REQ", "probe", selector]))
        frame = self.receive(ws)
        if frame == ["EOSE", "probe"]:
            return None
        if (len(frame) == 3 and frame[:2] == ["EVENT", "probe"] and isinstance(frame[2], dict)
                and self.receive(ws) == ["EOSE", "probe"]):
            return frame[2]
        raise ProbeError("Relay returned unexpected inbox history")


def listen_room(relay, tags, peer, text):
    with relay.session() as (ws, _):
        selector = {"kinds": [ROOM_KIND], "#t": [tags[0][1]], "authors": [peer], "limit": 0}
        ws.send(compact(["REQ", "probe", selector]))
        if relay.receive(ws) != ["EOSE", "probe"]:
            raise ProbeError("Room subscription did not start with empty history")
        print("Room subscription ready.", file=sys.stderr, flush=True)
        while True:
            frame = relay.receive(ws)
            if len(frame) != 3 or frame[:2] != ["EVENT", "probe"]:
                raise ProbeError("Unexpected room subscription frame")
            event = frame[2]
            verify_event(event)
            if event["kind"] != ROOM_KIND or event["tags"] != tags or event["pubkey"] != peer:
                raise ProbeError("Relay delivered an event outside the room subscription")
            if event["content"] == text:
                return event


def read_dm(relay, secret, peer, gift_id, text):
    selector = {"kinds": [GIFT_KIND], "#p": [public_key(secret)], "ids": [gift_id], "limit": 1}
    while True:
        with relay.session() as (ws, challenge):
            relay.authenticate(ws, challenge, secret)
            gift = relay.history(ws, selector)
        if gift is not None:
            break
        time.sleep(min(1, relay.remaining()))
    rumor = unwrap_gift(gift, secret)
    if gift["id"] != gift_id or rumor["pubkey"] != peer or rumor["content"] != text:
        raise ProbeError("Received DM did not match expected event, sender and run")
    # The first EVENT could have raced the relay's EOSE boundary. A new
    # subscription after that socket closed must replay the known event.
    with relay.session() as (ws, challenge):
        relay.authenticate(ws, challenge, secret)
        if relay.history(ws, selector) != gift:
            raise ProbeError("Relay did not replay the stored DM after reconnect")
    with relay.session() as (ws, _):
        ws.send(compact(["REQ", "anonymous", selector]))
        closed = relay.receive(ws)
        if not (len(closed) == 3 and closed[:2] == ["CLOSED", "anonymous"]
                and isinstance(closed[2], str) and closed[2].startswith("auth-required:")):
            raise ProbeError("Relay failed to close an unauthenticated DM subscription")
    with relay.session() as (ws, challenge):
        relay.authenticate(ws, challenge, PrivateKey())
        for query in (selector, {"ids": [gift_id], "limit": 1}):
            if relay.history(ws, query) is not None:
                raise ProbeError("Relay disclosed DM history to an unrelated authenticated subscriber")
    return gift


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enrollment", type=Path, help="site-local enrollment JSON from mish-event enroll --json")
    parser.add_argument("--ca", help="CA bundle for TLS when the event CA is absent from the system store")
    parser.add_argument("--timeout", type=int, default=120, help="seconds to wait for the operation (1–600)")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("keygen", help="create an independent disposable probe key").add_argument("key_file", type=Path)
    for action in ("room-listen", "room-send", "dm-send", "dm-recv"):
        command = commands.add_parser(action)
        command.add_argument("key_file", type=Path)
        command.add_argument("run_id")
        if action != "room-send":
            command.add_argument("peer_public_key")
        if action == "dm-recv":
            command.add_argument("gift_wrap_id")
    args = parser.parse_args()
    if args.action == "keygen":
        return args
    if args.enrollment is None:
        parser.error("--enrollment is required for relay operations")
    if not 1 <= args.timeout <= 600:
        parser.error("--timeout must be between 1 and 600 seconds")
    if not RUN_ID.fullmatch(args.run_id):
        parser.error("run ID must have 1–48 alphanumeric, underscore or hyphen characters and start alphanumeric")
    for name in ("peer_public_key", "gift_wrap_id"):
        value = getattr(args, name, None)
        if value is not None and not HEX_ID.fullmatch(value):
            parser.error(f"{name.replace('_', ' ')} must be 64 lowercase hexadecimal characters")
    return args


def run(args):
    if args.action == "keygen":
        return make_key(args.key_file)
    secret = read_key(args.key_file)
    peer = getattr(args, "peer_public_key", None)
    if peer is not None:
        PublicKeyXOnly(bytes.fromhex(peer))
        if peer == public_key(secret):
            raise ProbeError("Peer and local probe keys must be distinct")
    event_id, url, expiry = read_enrollment(args.enrollment)
    started_at = time.time()
    deadline = time.monotonic() + min(args.timeout, expiry - started_at)
    relay = Relay(url, ssl.create_default_context(cafile=args.ca), deadline)
    tags = [["t", f"mish:{event_id}"]]
    room = args.action.startswith("room-")
    text = f"Mish probe {'room' if room else 'DM'} {args.run_id} 🧭"
    if args.action == "room-listen":
        event = listen_room(relay, tags, peer, text)
    elif args.action == "dm-recv":
        event = read_dm(relay, secret, peer, args.gift_wrap_id, text)
    else:
        event = make_event(secret, ROOM_KIND, tags, text) if room else gift_wrap(secret, peer, text)
        with relay.session() as (ws, _):
            relay.submit(ws, "EVENT", event)
    return {
        "action": args.action,
        "kind": event["kind"],
        "mish_event_id": event_id,
        "nostr_event_id": event["id"],
        "observed_at": time.time(),
        "peer_public_key": peer,
        "public_key": public_key(secret),
        "relay": url,
        "run_id": args.run_id,
        "started_at": started_at,
    }


def main():
    args = parse_args()
    try:
        print(compact(run(args)))
    except ProbeError as error:
        sys.exit(f"Mish event probe: {error}")
    except TimeoutError:
        sys.exit("Mish event probe: timed out waiting for the relay or remote delivery")
    except ssl.SSLCertVerificationError as error:
        sys.exit(f"Mish event probe: relay certificate verification failed ({error.verify_message})")
    except (KeyError, ValueError, OSError, WebSocketException) as error:
        sys.exit(f"Mish event probe: {type(error).__name__} while running {args.action}")


if __name__ == "__main__":
    main()
