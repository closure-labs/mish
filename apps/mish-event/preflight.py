"""Check a Local Event gateway and compare the two sites before a trial."""

import argparse
from datetime import datetime, timezone
from ipaddress import IPv4Address, ip_address
from itertools import pairwise
import json
from pathlib import Path
import re
import stat
import subprocess
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key


REPORT_TYPE = "mish.local-event-preflight"
COMPARISON_TYPE = "mish.local-event-site-comparison"
SERIAL_BY_ID = Path("/dev/serial/by-id")
EVENT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
IDENTITY = re.compile(r"[0-9a-f]{32}")
PHY_FIELDS = {
    "frequency_hz": "frequency",
    "bandwidth_hz": "bandwidth",
    "spreading_factor": "spreading factor",
    "coding_rate": "coding rate",
}


class CheckError(ValueError):
    pass


def read_json(path, label):
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise CheckError(f"Cannot read {label} as JSON.") from None
    if not isinstance(document, dict):
        raise CheckError(f"{label.capitalize()} must be a JSON object.")
    return document


def match(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def timestamp(value):
    if type(value) is not int or value <= 0:
        raise CheckError("Event start and expiry must be positive Unix seconds.")
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise CheckError("Event start or expiry is outside the supported date range.") from None


def event_fields(document):
    event_id = document.get("event_id")
    if not match(event_id, EVENT_ID):
        raise CheckError("The event ID must be a lowercase slug of up to 63 characters.")
    starts_at = document.get("starts_at")
    expires_at = document.get("expires_at")
    if timestamp(starts_at) >= timestamp(expires_at):
        raise CheckError("The event expiry must be after the start.")
    return {"event_id": event_id, "starts_at": starts_at, "expires_at": expires_at}


def parse_relay_url(value):
    if isinstance(value, str):
        try:
            relay = urlsplit(value)
            if (relay.scheme == "wss" and relay.hostname and relay.port != 0
                    and relay.username is None and relay.path == "/relay"
                    and not relay.query and not relay.fragment):
                return relay
        except ValueError:
            pass
    raise CheckError("The relay must be a WSS URL ending in /relay.")


def absolute_path(value, label):
    if not isinstance(value, str) or not Path(value).is_absolute() or "\0" in value:
        raise CheckError(f"Configure an absolute path for {label}.")
    return Path(value)


def read_pem(path, label):
    try:
        if path.is_file():
            return path.read_bytes()
    except OSError:
        pass
    raise CheckError(f"The {label} must be a readable regular file.")


def cert_matches_hostname(certificate, hostname):
    try:
        alt_names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return False
    try:
        address = ip_address(hostname)
    except ValueError:
        hostname = hostname.casefold().rstrip(".")
        for name in alt_names.get_values_for_type(x509.DNSName):
            name = name.casefold().rstrip(".")
            if name == hostname or (name.startswith("*.") and hostname.partition(".")[2] == name[2:]):
                return True
        return False
    return address in alt_names.get_values_for_type(x509.IPAddress)


def check_tls(hostname, config, valid_from, valid_until):
    certificate_pem = read_pem(absolute_path(config.get("certificate_file"), "the TLS chain"), "TLS chain")
    private_key_pem = read_pem(absolute_path(config.get("key_file"), "the TLS private key"), "TLS private key")
    try:
        certificates = x509.load_pem_x509_certificates(certificate_pem)
        leaf = certificates[0]
        hostname_matches = cert_matches_hostname(leaf, hostname)
    except (ValueError, x509.DuplicateExtension):
        raise CheckError("The TLS chain must contain ordered PEM certificates with the leaf first.") from None
    if not hostname_matches:
        raise CheckError("The leaf certificate SAN does not match the relay hostname.")
    try:
        key = load_pem_private_key(private_key_pem, password=None)
        leaf_public = leaf.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        key_public = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise CheckError("Supply an unencrypted PEM private key and a supported leaf certificate.") from None
    if key_public != leaf_public:
        raise CheckError("The TLS private key does not match the leaf certificate.")
    for child, issuer in pairwise(certificates):
        try:
            child.verify_directly_issued_by(issuer)
        except (ValueError, TypeError, InvalidSignature, UnsupportedAlgorithm):
            raise CheckError("Put the TLS leaf first, followed by each certificate's direct signing issuer.") from None
    for certificate in certificates:
        if certificate.not_valid_before_utc > valid_from or certificate.not_valid_after_utc < valid_until:
            raise CheckError("The configured TLS chain must cover the remaining event window through expiry.")


def command_output(args, failure):
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise CheckError(failure) from None


def check_address(interface, address):
    output = command_output(["ip", "-j", "-4", "address", "show", "dev", interface],
                            f"Cannot inspect event interface {interface}.")
    try:
        links = json.loads(output)
        assigned = {
            row["local"] for link in links if link["ifname"] == interface
            for row in link.get("addr_info", []) if row["family"] == "inet"
        }
    except (ValueError, KeyError, TypeError):
        raise CheckError(f"Cannot read IPv4 addresses on event interface {interface}.") from None
    if address not in assigned:
        raise CheckError(f"Assign {address} to event interface {interface}.")


def check_device(value):
    path = absolute_path(value, "the RNode device")
    if (path.parent != SERIAL_BY_ID or not match(path.name, r"[-A-Za-z0-9_.:+]+")
            or path.name in (".", "..") or "REPLACE-WITH" in path.name):
        raise CheckError("Select the RNode's stable /dev/serial/by-id link.")
    try:
        if stat.S_ISLNK(path.lstat().st_mode) and stat.S_ISCHR(path.stat().st_mode):
            return
    except OSError:
        pass
    raise CheckError("The configured RNode link must resolve to an existing character device.")


def inspect_identity(value):
    identity_file = absolute_path(value, "the Reticulum identity")
    failure = "Cannot read the configured Reticulum identity."
    identity = command_output(["mish-event-gateway", "--inspect-identity", str(identity_file)], failure).strip()
    if not match(identity, IDENTITY):
        raise CheckError(failure)
    return identity


def radio_fields(document):
    fields = {key: document.get(key) for key in (*PHY_FIELDS,
        "tx_power_dbm", "short_airtime_percent", "long_airtime_percent",
    )}
    # Reticulum 1.2.9 checks these driver limits before opening the modem.
    for key, label, low, high in (
        ("frequency_hz", "frequency in Hz", 137_000_000, 3_000_000_000),
        ("bandwidth_hz", "bandwidth in Hz", 7_800, 1_625_000),
        ("spreading_factor", "spreading factor", 5, 12),
        ("coding_rate", "coding rate", 5, 8),
        ("tx_power_dbm", "transmit power in dBm", 0, 22),
    ):
        if type(fields[key]) is not int or not low <= fields[key] <= high:
            raise CheckError(f"Set LoRa {label} to an integer between {low} and {high}.")
    for key, label in (("short_airtime_percent", "short"), ("long_airtime_percent", "long")):
        if type(fields[key]) not in (int, float) or not 0.01 <= fields[key] <= 100:
            raise CheckError(f"Set the {label} airtime limit between 0.01 and 100 percent.")
    return fields


def check_site(config, now=None):
    now = datetime.now(timezone.utc) if now is None else now
    report = {
        "type": REPORT_TYPE, "version": 1, **event_fields(config),
        "relay_url": config.get("relay_url"), "interface": config.get("interface"),
        "address": config.get("address"), "backhaul": None, "errors": [],
    }
    relay = parse_relay_url(report["relay_url"])
    if not match(report["interface"], r"[A-Za-z0-9_.-]{1,15}"):
        raise CheckError("Configure a valid event interface name.")
    if not isinstance(report["address"], str):
        raise CheckError("Configure an IPv4 address for the event interface.")
    try:
        report["address"] = str(IPv4Address(report["address"]))
    except ValueError:
        raise CheckError("Configure an IPv4 address for the event interface.") from None

    def record(check, *args):
        try:
            return check(*args)
        except CheckError as error:
            report["errors"].append(str(error))
            return None

    starts = timestamp(report["starts_at"])
    expiry = timestamp(report["expires_at"])
    if now >= expiry:
        report["errors"].append("The configured event has expired.")
    valid_from = max(starts, min(now, expiry))
    record(check_address, report["interface"], report["address"])
    record(check_tls, relay.hostname, config, valid_from, expiry)

    if "backhaul" not in config:
        raise CheckError("The backhaul configuration must be an object or null.")
    backhaul = config["backhaul"]
    if backhaul is not None:
        if not isinstance(backhaul, dict):
            raise CheckError("The backhaul configuration must be an object or null.")
        fields = radio_fields(backhaul)
        peer = backhaul.get("peer_identity")
        if not match(peer, IDENTITY):
            raise CheckError("The approved peer must be a 32-character lowercase Reticulum identity hash.")
        record(check_device, backhaul.get("device"))
        identity = record(inspect_identity, backhaul.get("identity_file"))
        if identity == peer:
            report["errors"].append("The approved peer equals this gateway's Reticulum identity.")
        report["backhaul"] = {"local_identity": identity, "peer_identity": peer, **fields}

    report["ok"] = not report["errors"]
    return report


def comparison_site(report, label):
    if report.get("type") != REPORT_TYPE or type(report.get("version")) is not int or report["version"] != 1:
        raise CheckError(f"Use a Local Event preflight JSON report for {label}.")
    if report.get("ok") is not True:
        raise CheckError(f"Resolve the preflight errors on {label} and take a new report.")
    backhaul = report.get("backhaul")
    if not isinstance(backhaul, dict):
        raise CheckError(f"Enable and check the backhaul on {label}.")
    local = backhaul.get("local_identity")
    peer = backhaul.get("peer_identity")
    if not match(local, IDENTITY) or not match(peer, IDENTITY) or local == peer:
        raise CheckError(f"Check the distinct local and peer identities on {label}.")
    return event_fields(report), radio_fields(backhaul), local, peer


def compare_sites(site_a, site_b):
    event_a, radio_a, local_a, peer_a = comparison_site(site_a, "site A")
    event_b, radio_b, local_b, peer_b = comparison_site(site_b, "site B")
    errors = []
    if event_a != event_b:
        errors.append("Set the same event ID, start and expiry on both sites.")
    if local_a != peer_b or local_b != peer_a:
        errors.append("Each site's approved peer must match the other gateway's local Reticulum identity.")
    for key, label in PHY_FIELDS.items():
        if radio_a[key] != radio_b[key]:
            errors.append(f"Set the same LoRa {label} on both sites.")
    return {"type": COMPARISON_TYPE, "version": 1, "ok": not errors, "errors": errors}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check this site's configured gateway")
    check.add_argument("--config", required=True, type=Path)
    check.add_argument("--json", action="store_true", help="print a public site report")
    pair = commands.add_parser("compare", help="compare two successful public site reports")
    pair.add_argument("site_a", type=Path)
    pair.add_argument("site_b", type=Path)
    pair.add_argument("--json", action="store_true", help="print the comparison result as JSON")
    args = parser.parse_args(argv)

    try:
        if args.command == "check":
            report = check_site(read_json(args.config, "the gateway configuration"))
        else:
            report = compare_sites(read_json(args.site_a, "site A report"), read_json(args.site_b, "site B report"))
    except CheckError as error:
        report = {
            "type": REPORT_TYPE if args.command == "check" else COMPARISON_TYPE,
            "version": 1, "ok": False, "errors": [str(error)],
        }

    if args.json:
        print(json.dumps(report, indent=2, allow_nan=False))
    elif not report["ok"]:
        print("Preflight failed." if args.command == "check" else "Site comparison failed.")
        for error in report["errors"]:
            print(f"  - {error}")
    elif args.command == "check":
        print(f"Preflight passed for {report['relay_url']} on {report['interface']}.")
        if report["backhaul"] is not None:
            print(f"Local Reticulum identity {report['backhaul']['local_identity']}")
    else:
        print("Both sites match on event window, reciprocal identities and LoRa link parameters.")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
