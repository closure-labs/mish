import io
import pickle
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

import radio_status


KEY = "01" * 32


def rnode(**overrides):
    return {
        "type": "RNodeInterface", "short_name": "Event RNode", "status": True,
        "rxb": 22, "txb": 30, "bitrate": 3200, "noise_floor": -112,
        "airtime_short": 0, "airtime_long": 1.5, "channel_load_short": 2,
        "channel_load_long": 3, "interference": -85, **overrides,
    }


class RadioStatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / "config"
        self.config.write_text(
            "[reticulum]\nshare_instance = yes\nshared_instance_type = unix\n"
            f"instance_name = mish-event\nrpc_key = {KEY}\n[interfaces]\n"
        )

    def test_queries_the_shared_daemon_once(self):
        response = {"interfaces": [rnode()]}
        with patch.object(radio_status, "Client") as client:
            connection = client.return_value.__enter__.return_value
            connection.recv_bytes.return_value = pickle.dumps(response)
            result = radio_status.read_stats(self.config)
        client.assert_called_once_with("\0rns/mish-event/rpc", family="AF_UNIX", authkey=bytes.fromhex(KEY))
        connection.send.assert_called_once_with({"get": "interface_stats"})
        connection.poll.assert_called_once_with(2)
        self.assertEqual(result, response)

    def test_reports_rf_values_and_filters_identifiers(self):
        stats = {"network_id": b"private", "interfaces": [
            {"type": "LocalServerInterface", "short_name": "Shared Instance", "status": True},
            rnode(ifac_netname="private", hash=b"private", interference_last_dbm=-94),
        ]}
        self.assertEqual(radio_status.radio_snapshot(stats, 1000), {
            "version": 1,
            "sampled_at": 1000,
            "rnode": {
                "name": "Event RNode", "online": True, "rx_bytes": 22, "tx_bytes": 30,
                "bitrate_bps": 3200, "noise_floor_dbm": -112, "interference_dbm": -85,
                "airtime_short_percent": 0, "airtime_long_percent": 1.5,
                "channel_load_short_percent": 2, "channel_load_long_percent": 3,
            },
        })

    def test_unavailable_and_invalid_measurements_are_null(self):
        stats = {"interfaces": [rnode(noise_floor=None, interference=None, rxb=-1)]}
        report = radio_status.radio_snapshot(stats, 1000)["rnode"]
        self.assertIsNone(report["noise_floor_dbm"])
        self.assertIsNone(report["airtime_short_percent"])
        self.assertIsNone(report["channel_load_long_percent"])
        self.assertIsNone(report["rx_bytes"])

        stats = {"interfaces": [rnode(airtime_long=float("nan"), channel_load_short=120)]}
        report = radio_status.radio_snapshot(stats, 1000)["rnode"]
        self.assertIsNone(report["airtime_long_percent"])
        self.assertIsNone(report["channel_load_short_percent"])

    def test_missing_offline_or_ambiguous_rnode_fails(self):
        for interfaces in ([], [rnode(status=False)], [rnode(), rnode()]):
            with self.subTest(interfaces=interfaces):
                with self.assertRaises(radio_status.RadioStatusError):
                    radio_status.radio_snapshot({"interfaces": interfaces}, 1000)

    def test_never_connects_with_non_unix_config(self):
        self.config.write_text(self.config.read_text().replace("unix", "tcp"))
        with patch.object(radio_status, "Client") as client:
            with self.assertRaisesRegex(radio_status.RadioStatusError, "client configuration"):
                radio_status.read_stats(self.config)
        client.assert_not_called()

    def test_timeout_and_non_data_reply_fail(self):
        with patch.object(radio_status, "Client") as client:
            connection = client.return_value.__enter__.return_value
            connection.poll.return_value = False
            with self.assertRaisesRegex(radio_status.RadioStatusError, "did not return"):
                radio_status.read_stats(self.config)
            connection.recv_bytes.assert_not_called()

            connection.poll.return_value = True
            connection.recv_bytes.return_value = pickle.dumps(date(2026, 12, 5))
            with self.assertRaisesRegex(radio_status.RadioStatusError, "invalid interface statistics"):
                radio_status.read_stats(self.config)

    def test_cli_does_not_print_credentials_on_connection_failure(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("sys.argv", ["radio_status.py", "--config", str(self.config)]), \
                patch.object(radio_status, "Client", side_effect=FileNotFoundError(KEY)), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(radio_status.main(), 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Reticulum status socket", stderr.getvalue())
        self.assertNotIn(KEY, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
