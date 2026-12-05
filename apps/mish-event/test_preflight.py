"""Read-only site and pair commissioning checks."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from ipaddress import IPv4Address
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

import preflight


NOW = datetime(2026, 12, 5, 18, tzinfo=timezone.utc)
IDENTITY_A = "a" * 32
IDENTITY_B = "b" * 32
PHY = {
    "frequency_hz": 915000000, "bandwidth_hz": 125000, "spreading_factor": 7,
    "coding_rate": 5, "tx_power_dbm": 12, "short_airtime_percent": 2,
    "long_airtime_percent": 0.5,
}


def issue_certificate(key, names, start, expiry, *, label="test fixture", issuer=None):
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, label)])
    issuer_name, signer = issuer or (name, key)
    builder = (
        x509.CertificateBuilder().subject_name(name).issuer_name(issuer_name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(start).not_valid_after(expiry)
    )
    if names:
        builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
    return builder.sign(signer, None).public_bytes(Encoding.PEM)


def private_pem(key):
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())


def site_report(local_identity, peer_identity):
    return {
        "type": preflight.REPORT_TYPE, "version": 1, "ok": True,
        "event_id": "winter-event", "starts_at": int(NOW.timestamp()),
        "expires_at": int((NOW + timedelta(hours=8)).timestamp()),
        "backhaul": {"local_identity": local_identity, "peer_identity": peer_identity, **PHY},
    }


class SiteTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.certificate = self.directory / "chain.pem"
        self.key_file = self.directory / "private.pem"
        self.key = Ed25519PrivateKey.generate()
        self.key_file.write_bytes(private_pem(self.key))
        self.config = {
            "event_id": "winter-event", "starts_at": int((NOW + timedelta(hours=1)).timestamp()),
            "expires_at": int((NOW + timedelta(hours=9)).timestamp()),
            "relay_url": "wss://gate.event.example/relay", "interface": "eth1",
            "address": "10.34.1.1", "certificate_file": str(self.certificate),
            "key_file": str(self.key_file), "backhaul": None,
        }
        self.set_certificate()

    def set_certificate(self, names=None, start=NOW + timedelta(minutes=10), expiry=NOW + timedelta(days=1)):
        if names is None:
            names = [x509.DNSName("*.event.example")]
        self.certificate.write_bytes(issue_certificate(self.key, names, start, expiry))

    def run_check(self, now=NOW):
        with patch.object(preflight, "check_address") as address:
            report = preflight.check_site(self.config, now)
        address.assert_called_once_with("eth1", "10.34.1.1")
        return report

    def test_scheduled_site_accepts_certificate_covering_the_event(self):
        report = self.run_check()
        self.assertTrue(report["ok"])
        self.assertIsNone(report["backhaul"])
        self.assertEqual(report["expires_at"], self.config["expires_at"])
        self.assertNotIn(str(self.directory), json.dumps(report))

    def test_wrong_wildcard_level_and_missing_san_fail(self):
        for names in ([x509.DNSName("*.example")], []):
            with self.subTest(names=names):
                self.set_certificate(names=names)
                report = self.run_check()
                self.assertFalse(report["ok"])
                self.assertIn("does not match", report["errors"][0])

    def test_ip_address_matches_ip_san(self):
        self.config["relay_url"] = "wss://10.34.1.1:8443/relay"
        self.set_certificate(names=[x509.IPAddress(IPv4Address("10.34.1.1"))])
        self.assertTrue(self.run_check()["ok"])

    def test_wrong_key_or_insufficient_chain_lifetime_fails(self):
        self.key_file.write_bytes(private_pem(Ed25519PrivateKey.generate()))
        self.assertIn("private key does not match", self.run_check()["errors"][0])
        self.key_file.write_bytes(private_pem(self.key))
        with self.certificate.open("ab") as chain:
            chain.write(issue_certificate(self.key, None, NOW, NOW + timedelta(hours=8)))
        self.assertIn("through expiry", self.run_check()["errors"][0])

    def test_chain_accepts_a_direct_issuer_and_rejects_unrelated_certificates(self):
        issuer_key = Ed25519PrivateKey.generate()
        issuer_name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test issuer")])
        expiry = NOW + timedelta(days=1)
        leaf = issue_certificate(
            self.key, [x509.DNSName("*.event.example")], NOW, expiry, issuer=(issuer_name, issuer_key),
        )
        issuer = issue_certificate(issuer_key, None, NOW, expiry, label="test issuer")
        self.certificate.write_bytes(leaf + issuer)
        self.assertTrue(self.run_check()["ok"])
        for label in ("other issuer", "test issuer"):
            with self.subTest(label=label):
                unrelated = issue_certificate(Ed25519PrivateKey.generate(), None, NOW, expiry, label=label)
                self.certificate.write_bytes(leaf + unrelated)
                result = self.run_check()
                self.assertFalse(result["ok"])
                self.assertIn("direct signing issuer", result["errors"][0])

    def test_expired_event_fails_while_preserving_other_diagnostics(self):
        report = self.run_check(now=NOW + timedelta(hours=9))
        self.assertFalse(report["ok"])
        self.assertIn("The configured event has expired.", report["errors"])

    def test_backhaul_report_exports_only_public_identity_and_parameters(self):
        self.config["backhaul"] = {
            "device": "/dev/serial/by-id/a-radio-id", "identity_file": "/secrets/private-identity",
            "peer_identity": IDENTITY_B, **PHY,
        }
        with patch.object(preflight, "check_device") as device, patch.object(
            preflight, "inspect_identity", return_value=IDENTITY_A,
        ):
            report = self.run_check()
        device.assert_called_once_with("/dev/serial/by-id/a-radio-id")
        self.assertTrue(report["ok"])
        self.assertEqual(report["backhaul"], {"local_identity": IDENTITY_A, "peer_identity": IDENTITY_B, **PHY})
        serialized = json.dumps(report)
        for sensitive in ("/secrets/", "a-radio-id", str(self.directory)):
            self.assertNotIn(sensitive, serialized)

    def test_own_identity_is_rejected_as_peer(self):
        self.config["backhaul"] = {"peer_identity": IDENTITY_A, **PHY}
        with patch.object(preflight, "check_device"), patch.object(
            preflight, "inspect_identity", return_value=IDENTITY_A,
        ):
            report = self.run_check()
        self.assertFalse(report["ok"])
        self.assertIn("equals this gateway", report["errors"][0])

    def test_device_must_be_a_symlink_to_a_character_device(self):
        link = self.directory / "usb-rnode"
        self.addCleanup(link.unlink)
        link.symlink_to("/dev/null")
        with patch.object(preflight, "SERIAL_BY_ID", self.directory):
            preflight.check_device(str(link))
            link.unlink()
            link.symlink_to(self.key_file)
            with self.assertRaisesRegex(preflight.CheckError, "existing character device"):
                preflight.check_device(str(link))
            with self.assertRaisesRegex(preflight.CheckError, "stable"):
                preflight.check_device("/dev/ttyUSB0")


class CommandTests(unittest.TestCase):
    def test_address_is_checked_on_the_configured_interface(self):
        value = [
            {"ifname": "eth1", "addr_info": [{"family": "inet", "local": "10.34.1.1"}]},
            {"ifname": "eth2", "addr_info": [{"family": "inet", "local": "10.34.1.2"}]},
        ]
        with patch.object(preflight, "command_output", return_value=json.dumps(value)) as command:
            preflight.check_address("eth1", "10.34.1.1")
            self.assertEqual(command.call_args.args[0], ["ip", "-j", "-4", "address", "show", "dev", "eth1"])
            with self.assertRaisesRegex(preflight.CheckError, "Assign 10.34.1.2 to event interface eth1"):
                preflight.check_address("eth1", "10.34.1.2")

    def test_failed_identity_command_does_not_display_its_output(self):
        failure = subprocess.CalledProcessError(1, "test", output="private value", stderr="private value")
        with patch.object(preflight.subprocess, "run", side_effect=failure):
            with self.assertRaisesRegex(preflight.CheckError, r"^Cannot read the configured Reticulum identity\.$"):
                preflight.inspect_identity("/secrets/private-identity")


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.site_a = site_report(IDENTITY_A, IDENTITY_B)
        self.site_b = site_report(IDENTITY_B, IDENTITY_A)

    def test_reciprocal_sites_can_have_separate_airtime_and_transmit_limits(self):
        self.site_b["backhaul"].update(tx_power_dbm=14, short_airtime_percent=3, long_airtime_percent=1)
        self.assertTrue(preflight.compare_sites(self.site_a, self.site_b)["ok"])

    def test_matching_sites_must_still_use_supported_radio_frequency_and_bandwidth(self):
        for field, label, low, high in (
            ("frequency_hz", "frequency", 137_000_000, 3_000_000_000),
            ("bandwidth_hz", "bandwidth", 7_800, 1_625_000),
        ):
            for value in (low - 1, low, high, high + 1):
                with self.subTest(field=field, value=value):
                    site_a = site_report(IDENTITY_A, IDENTITY_B)
                    site_b = site_report(IDENTITY_B, IDENTITY_A)
                    for site in (site_a, site_b):
                        site["backhaul"][field] = value
                    if low <= value <= high:
                        self.assertTrue(preflight.compare_sites(site_a, site_b)["ok"])
                    else:
                        with self.assertRaisesRegex(preflight.CheckError, f"LoRa {label}"):
                            preflight.compare_sites(site_a, site_b)

    def test_reports_all_pair_mismatches(self):
        self.site_b["event_id"] = "other-event"
        self.site_b["backhaul"].update(peer_identity="c" * 32, frequency_hz=868000000)
        result = preflight.compare_sites(self.site_a, self.site_b)
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["errors"]), 3)
        for error, expected in zip(result["errors"], ("same event", "other gateway", "LoRa frequency")):
            self.assertIn(expected, error)

    def test_failing_and_lan_only_snapshots_cannot_be_compared(self):
        self.site_a["ok"] = False
        with self.assertRaisesRegex(preflight.CheckError, "preflight errors on site A"):
            preflight.compare_sites(self.site_a, self.site_b)
        self.site_a.update(ok=True, backhaul=None)
        with self.assertRaisesRegex(preflight.CheckError, "backhaul on site A"):
            preflight.compare_sites(self.site_a, self.site_b)

    def test_cli_prints_machine_readable_failure_for_bad_report(self):
        with TemporaryDirectory() as directory:
            report = Path(directory) / "not-json"
            report.write_text("private invalid content", encoding="utf-8")
            with redirect_stdout(StringIO()) as output:
                result = preflight.main(["compare", str(report), str(report), "--json"])
        self.assertEqual(result, 1)
        self.assertEqual(json.loads(output.getvalue())["errors"], ["Cannot read site A report as JSON."])


if __name__ == "__main__":
    unittest.main()
