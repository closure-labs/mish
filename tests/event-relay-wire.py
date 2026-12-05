"""Run signed Nostr wire checks against a Mish relay with normal TLS verification."""

import argparse
import base64
from contextlib import closing
import hashlib
from html.parser import HTMLParser
from http.client import HTTPSConnection
import json
import ssl
import time
from urllib.parse import urljoin, urlsplit

from coincurve import PrivateKey
from websockets.sync.client import connect


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def public_key(secret):
    return secret.public_key_xonly.format().hex()


def sign(secret, kind, tags, content, created_at=None):
    created_at = int(time.time()) if created_at is None else created_at
    pubkey = public_key(secret)
    event_id = hashlib.sha256(compact([0, pubkey, created_at, kind, tags, content]).encode()).digest()
    return {
        "id": event_id.hex(),
        "pubkey": pubkey,
        "created_at": created_at,
        "kind": kind,
        "tags": tags,
        "content": content,
        "sig": secret.sign_schnorr(event_id).hex(),
    }


def receive(ws):
    return json.loads(ws.recv(timeout=10))


def publish(ws, event, accepted=True):
    ws.send(compact(["EVENT", event]))
    reply = receive(ws)
    assert reply[:3] == ["OK", event["id"], accepted], reply
    return reply


def authenticate(ws, url, challenge, secret):
    event = sign(secret, 22242, [["relay", url], ["challenge", challenge]], "")
    ws.send(compact(["AUTH", event]))
    reply = receive(ws)
    assert reply[:3] == ["OK", event["id"], True], reply


def challenge(ws):
    frame = receive(ws)
    assert frame[0] == "AUTH", frame
    return frame[1]


def subscribe(ws, name, filters):
    ws.send(compact(["REQ", name, filters]))
    history = []
    while True:
        frame = receive(ws)
        if frame == ["EOSE", name]:
            return history
        assert frame[:2] == ["EVENT", name], frame
        history.append(frame[2])


def open_relay(url, tls):
    return connect(url, ssl=tls, open_timeout=10, close_timeout=1, proxy=None)


def assert_idle(ws):
    try:
        unexpected = ws.recv(timeout=1)
    except TimeoutError:
        return
    raise AssertionError(f"unexpected Nostr frame: {unexpected!r}")


class BundleAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.stylesheets = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("src"):
            self.scripts.append(attrs["src"])
        if tag == "link" and attrs.get("href"):
            rel = (attrs.get("rel") or "").split()
            if "stylesheet" in rel:
                self.stylesheets.append(attrs["href"])
            if "modulepreload" in rel:
                self.scripts.append(attrs["href"])


def fetch(edge, path, content_types):
    edge.request("GET", path)
    response = edge.getresponse()
    assert response.status == 200, (path, response.status)
    content_type = response.headers.get_content_type()
    assert content_type in content_types, (path, content_type)
    body = response.read()
    assert body, f"empty response for {path}"
    return body


def check_web(relay_url, tls):
    relay = urlsplit(relay_url)
    origin = f"https://{relay.netloc}/"
    with closing(HTTPSConnection(relay.hostname, relay.port, context=tls, timeout=10)) as edge:
        page = fetch(edge, "/", {"text/html"}).decode("utf-8")
        assert "BitChat Local Event" in page
        assets = BundleAssets()
        assets.feed(page)
        assets.close()
        assert assets.scripts and assets.stylesheets, "the packaged page must link JS and CSS"
        for links, content_types in (
            (assets.scripts, {"text/javascript", "application/javascript"}),
            (assets.stylesheets, {"text/css"}),
        ):
            for link in links:
                asset = urlsplit(urljoin(origin, link))
                assert asset.scheme == "https" and asset.netloc == relay.netloc, link
                assert asset.path.startswith("/assets/"), link
                target = asset.path + (f"?{asset.query}" if asset.query else "")
                fetch(edge, target, content_types)


def exercise(url, event_id, tls, empty):
    # Fixed disposable app keys let the reset phase reconnect as the same identities.
    sender, recipient, observer = (PrivateKey(number.to_bytes(32, "big")) for number in (4, 5, 6))
    room_tags = [["t", "mish:" + event_id]]
    room_filter = {"kinds": [20000], "#t": [room_tags[0][1]]}
    dm_tags = [["p", public_key(recipient)]]
    dm_filter = {"kinds": [1059], "#p": [public_key(recipient)]}

    if empty:
        with open_relay(url, tls) as inbox:
            authenticate(inbox, url, challenge(inbox), recipient)
            assert subscribe(inbox, "reset", {}) == []
        return

    with open_relay(url, tls) as reader, open_relay(url, tls) as writer:
        challenge(reader)
        challenge(writer)
        assert subscribe(reader, "room", room_filter) == []
        room_event = sign(sender, 20000, room_tags, "🏕" * 40)
        publish(writer, room_event)
        assert receive(reader) == ["EVENT", "room", room_event]
        publish(writer, sign(sender, 20000, room_tags, "🏕" * 40 + "!"), accepted=False)
        publish(writer, sign(sender, 20000, room_tags + [["g", "abc"]], "has geohash"), accepted=False)
        publish(writer, sign(sender, 20000, [["t", "mish:other"]], "wrong room"), accepted=False)
        publish(writer, sign(sender, 20000, room_tags, "late", int(time.time()) - 61),
                accepted=False)
        invalid = sign(sender, 20000, room_tags, "should never arrive")
        invalid["sig"] = "00" * 64
        publish(writer, invalid, accepted=False)
        assert_idle(reader)

        # The relay sees a signed, opaque kind 1059 payload. This wire fixture
        # deliberately does not implement a BitChat client's NIP-44 codec.
        opaque = base64.b64encode(bytes(range(256)) * 3).decode()
        offline_dm = sign(PrivateKey(), 1059, dm_tags, opaque, int(time.time()) - 3600)
        publish(writer, offline_dm)
        oversize = sign(PrivateKey(), 1059, dm_tags, opaque * 5)
        writer.send(compact(["EVENT", oversize]))
        assert receive(writer) == ["NOTICE", "event exceeded max size"]

        with open_relay(url, tls) as inbox, open_relay(url, tls) as unauthorized:
            recipient_challenge = challenge(inbox)
            inbox.send(compact(["REQ", "needs-auth", dm_filter]))
            assert receive(inbox)[:2] == ["CLOSED", "needs-auth"]
            authenticate(inbox, url, recipient_challenge, recipient)
            assert subscribe(inbox, "room-after", room_filter) == []
            assert subscribe(inbox, "dm", dm_filter) == [offline_dm]

            authenticate(unauthorized, url, challenge(unauthorized), observer)
            assert subscribe(unauthorized, "wide", {}) == []
            assert subscribe(unauthorized, "recipient-filter", dm_filter) == []
            second_dm = sign(PrivateKey(), 1059, dm_tags, opaque)
            publish(writer, second_dm)
            assert receive(inbox) == ["EVENT", "dm", second_dm]
            assert_idle(unauthorized)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("event_id")
    parser.add_argument("ca")
    parser.add_argument("--empty", action="store_true")
    parser.add_argument("--check-web", action="store_true",
                        help="fetch the packaged web entry point and its JS/CSS over trusted HTTPS")
    args = parser.parse_args()
    tls = ssl.create_default_context(cafile=args.ca)
    if args.check_web:
        check_web(args.url, tls)
    exercise(args.url, args.event_id, tls, args.empty)


if __name__ == "__main__":
    main()
