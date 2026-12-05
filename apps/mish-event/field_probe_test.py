"""Wire compatibility and disposable key tests for the terminal field probe."""

import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from coincurve import PrivateKey

import field_probe as probe


FIXTURE = Path(__file__).resolve().parents[2] / "clients" / "fixtures" / "local-event-v1.json"


class FieldProbeTest(unittest.TestCase):
    def test_nip44_published_vector(self):
        # https://github.com/nostr-protocol/nips/blob/master/44.md#tests-and-code
        alice, bob = (PrivateKey(number.to_bytes(32, "big")) for number in (1, 2))
        expected = (
            "AgAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABee0G5VSK0/9YypIObAtD"
            "KfYEAjD35uVkHyB0F4DwrcNaCXlCWZKaArsGrY6M9wnuTMxWfp1RTN9Xga8no+kF5Vsb"
        )
        encrypted = probe.nip44_encrypt(alice, probe.public_key(bob), "a", (1).to_bytes(32, "big"))
        self.assertEqual(encrypted, expected)
        self.assertEqual(probe.nip44_decrypt(bob, probe.public_key(alice), expected), "a")
        corrupt = bytearray(base64.b64decode(expected))
        corrupt[-1] ^= 1
        with self.assertRaisesRegex(probe.ProbeError, "authentication code"):
            probe.nip44_decrypt(bob, probe.public_key(alice), base64.b64encode(corrupt).decode())

    def test_shared_local_event_fixture(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for frame in ("room_frame", "auth_frame"):
            with self.subTest(frame=frame):
                probe.verify_event(fixture[frame][1])
        recipient = PrivateKey(bytes.fromhex(fixture["dm_test_recipient_secret_key"]))
        rumor = probe.unwrap_gift(fixture["dm_frame"][1], recipient)
        self.assertEqual(rumor["id"], fixture["dm_expected_rumor_id"])
        self.assertEqual(rumor["pubkey"], fixture["dm_expected_sender_pubkey"])
        self.assertEqual(rumor["content"], fixture["dm_expected_content"])

    def test_generated_gift_obeys_relay_bounds_and_recipient(self):
        sender, recipient = PrivateKey(), PrivateKey()
        text = "🧭" * 40
        gift = probe.gift_wrap(sender, probe.public_key(recipient), text)
        self.assertNotIn(text, probe.compact(gift))
        self.assertLessEqual(len(probe.compact(gift).encode()), probe.EVENT_BYTES)
        self.assertNotEqual(gift["pubkey"], probe.public_key(sender))
        rumor = probe.unwrap_gift(gift, recipient)
        self.assertEqual((rumor["pubkey"], rumor["content"]), (probe.public_key(sender), text))
        with self.assertRaisesRegex(probe.ProbeError, "different recipient"):
            probe.unwrap_gift(gift, PrivateKey())
        gift["sig"] = "00" * 64
        with self.assertRaisesRegex(probe.ProbeError, "signature"):
            probe.unwrap_gift(gift, recipient)

    def test_key_file_is_private_and_never_replaced(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "probe.key"
            report = probe.make_key(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(report, {"public_key": probe.public_key(probe.read_key(path))})
            with self.assertRaises(FileExistsError):
                probe.make_key(path)
            link = path.with_suffix(".link")
            link.symlink_to(path)
            with self.assertRaises(OSError):
                probe.read_key(link)
            path.chmod(0o644)
            with self.assertRaisesRegex(probe.ProbeError, "private"):
                probe.read_key(path)
            path.chmod(0o600)
            path.write_bytes(b"\x01")
            with self.assertRaisesRegex(probe.ProbeError, "size"):
                probe.read_key(path)

    def test_enrollment_requires_local_event_wss_and_live_window(self):
        enrollment = {
            "type": "mish.local-event", "version": 1, "event_id": "demo",
            "relay": "wss://mish.test:8443/relay", "expires_at": int(time.time()) + 60,
        }
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "enrollment.json"
            path.write_text(json.dumps(enrollment), encoding="utf-8")
            self.assertEqual(probe.read_enrollment(path), ("demo", enrollment["relay"], enrollment["expires_at"]))
            for change in (
                {"relay": "ws://mish.test/relay"}, {"relay": "wss://mish.test/relay?"},
                {"relay": "wss://user@mish.test/relay"}, {"event_id": "a" * 64}, {"expires_at": 1},
            ):
                with self.subTest(change=change):
                    path.write_text(json.dumps(enrollment | change), encoding="utf-8")
                    with self.assertRaises(probe.ProbeError):
                        probe.read_enrollment(path)


if __name__ == "__main__":
    unittest.main()
