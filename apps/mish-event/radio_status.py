#!/usr/bin/env python3
"""Take a read-only RF snapshot from the running Local Event Reticulum daemon."""

import argparse
import configparser
import io
import json
import math
import pickle
import re
import sys
import time
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client
from pathlib import Path


class RadioStatusError(Exception):
    pass


class StatsUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        # Reticulum encodes interface statistics as plain Python data.
        raise pickle.UnpicklingError("Unexpected object in the Reticulum statistics")


def read_stats(config_path):
    config = configparser.ConfigParser(interpolation=None)
    try:
        with config_path.open(encoding="utf-8") as source:
            config.read_file(source)
        settings = config["reticulum"]
        instance = settings["instance_name"]
        key = settings["rpc_key"]
        if not (
            settings.getboolean("share_instance")
            and settings["shared_instance_type"].lower() == "unix"
            and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", instance)
            and re.fullmatch(r"[0-9a-fA-F]{64}", key)
        ):
            raise ValueError
    except (OSError, UnicodeError, KeyError, ValueError, configparser.Error):
        raise RadioStatusError("Could not read the Local Event Reticulum client configuration.") from None

    # Match the status query and authenticated local RPC framing in Reticulum
    # 1.2.9. Connecting directly leaves network, cache and modem state alone.
    try:
        with Client(f"\0rns/{instance}/rpc", family="AF_UNIX", authkey=bytes.fromhex(key)) as connection:
            connection.send({"get": "interface_stats"})
            if not connection.poll(2):
                raise RadioStatusError("The Local Event Reticulum daemon did not return radio statistics.")
            payload = connection.recv_bytes(1024 * 1024)
    except (OSError, EOFError, AuthenticationError):
        raise RadioStatusError("Could not connect to the Local Event Reticulum status socket.") from None

    try:
        return StatsUnpickler(io.BytesIO(payload)).load()
    except (pickle.UnpicklingError, EOFError, ValueError, OverflowError):
        raise RadioStatusError("Reticulum returned invalid interface statistics.") from None


def measurement(value, minimum=None, maximum=None):
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        return None
    if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        return None
    return value


def radio_snapshot(stats, sampled_at):
    if not isinstance(stats, dict) or not isinstance(stats.get("interfaces"), list):
        raise RadioStatusError("Reticulum returned invalid interface statistics.")
    rnodes = [
        item for item in stats["interfaces"]
        if isinstance(item, dict) and item.get("type") == "RNodeInterface"
        and item.get("short_name") == "Event RNode"
    ]
    if len(rnodes) != 1:
        raise RadioStatusError("The Local Event Reticulum daemon did not report exactly one Event RNode.")
    rnode = rnodes[0]
    if rnode.get("status") is not True:
        raise RadioStatusError("The Local Event RNode is offline.")

    # Reticulum starts the percentages at zero before the modem sends its
    # first channel report. The same report sets all four and the noise floor.
    noise_floor = measurement(rnode.get("noise_floor"))
    rf = {
        f"{key}_percent": measurement(rnode.get(key), 0, 100) if noise_floor is not None else None
        for key in ("airtime_short", "airtime_long", "channel_load_short", "channel_load_long")
    }
    return {
        "version": 1,
        "sampled_at": sampled_at,
        "rnode": {
            "name": "Event RNode",
            "online": True,
            "rx_bytes": measurement(rnode.get("rxb"), 0),
            "tx_bytes": measurement(rnode.get("txb"), 0),
            "bitrate_bps": measurement(rnode.get("bitrate"), 0),
            "noise_floor_dbm": noise_floor,
            "interference_dbm": measurement(rnode.get("interference")),
            **rf,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Local Event Reticulum client config file")
    args = parser.parse_args()
    try:
        snapshot = radio_snapshot(read_stats(args.config), int(time.time()))
    except RadioStatusError as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(snapshot, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
