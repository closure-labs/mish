"""Serve the built Local Event web client over test-only loopback HTTPS."""

import argparse
import base64
from contextlib import ExitStack, closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
from tempfile import TemporaryDirectory
import time


EVENT_ID = "web-check"


def loopback_ports():
    with socket.socket() as edge, socket.socket() as relay:
        for candidate in (edge, relay):
            candidate.bind(("127.0.0.1", 0))
        return edge.getsockname()[1], relay.getsockname()[1]


def certificate(openssl, path):
    cert, key = path / "certificate", path / "private-key"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-noenc", "-days", "1",
         "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
         "-keyout", key, "-out", cert],
        check=True, capture_output=True,
    )
    pem = subprocess.check_output([openssl, "x509", "-in", cert, "-pubkey", "-noout"])
    der = subprocess.check_output([openssl, "pkey", "-pubin", "-outform", "DER"], input=pem)
    return cert, base64.b64encode(hashlib.sha256(der).digest()).decode("ascii")


def write_configs(scratch, webroot, edge_port, backend_port, now, expires_at):
    origin = f"https://localhost:{edge_port}"
    relay = f"wss://localhost:{edge_port}/relay"
    (scratch / "relay.toml").write_text(f'''[info]
relay_url = "{relay}"

[network]
address = "127.0.0.1"
port = {backend_port}

[database]
data_directory = {json.dumps(str(scratch))}

[authorization]
nip42_auth = true
nip42_dms = true

[mish_event]
event_id = "{EVENT_ID}"
starts_at = {now - 10}
expires_at = {expires_at}
socket_path = {json.dumps(str(scratch / 'gateway.sock'))}
live_window_seconds = 60
feed_limit = 128
event_limit = 4096
bridge_enabled = false
''')
    (scratch / "Caddyfile").write_text(f'''{{
    admin off
    persist_config off
    auto_https off
    ocsp_stapling off
    servers {{
        protocols h1 h2
    }}
}}
{origin} {{
    bind 127.0.0.1
    tls "{{$CREDENTIALS_DIRECTORY}}/certificate" "{{$CREDENTIALS_DIRECTORY}}/private-key"
    handle /relay {{
        rewrite * /
        reverse_proxy 127.0.0.1:{backend_port}
    }}
    handle {{
        root * {json.dumps(str(webroot))}
        header Content-Security-Policy "connect-src 'self' {relay}; object-src 'none'; base-uri 'self'"
        file_server
    }}
}}
''')
    return origin


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def wait_for_https(cert, port, processes):
    tls = ssl.create_default_context(cafile=str(cert))
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if any(process.poll() is not None for process in processes):
            raise RuntimeError("a Local Event test server exited during startup")
        try:
            with closing(http.client.HTTPSConnection("localhost", port, context=tls, timeout=1)) as edge:
                edge.request("GET", "/")
                response = edge.getresponse()
                page = response.read()
                if response.status == 200 and b"BitChat Local Event" in page:
                    edge.request("GET", "/relay", headers={"Accept": "application/nostr+json"})
                    relay = edge.getresponse()
                    if relay.status == 200 and relay.headers.get_content_type() == "application/nostr+json":
                        return
        except OSError:
            pass
        time.sleep(0.1)
    raise RuntimeError("Caddy did not serve the bundled Local Event page over trusted TLS")


def run(args):
    with TemporaryDirectory(prefix="mish-web-") as directory, ExitStack() as cleanup:
        scratch = Path(directory)
        cert, spki = certificate(args.openssl, scratch)
        edge_port, backend_port = loopback_ports()
        now = int(time.time())
        expires_at = now + 180
        origin = write_configs(scratch, args.webroot.resolve(), edge_port, backend_port, now, expires_at)
        environment = dict(
            os.environ,
            HOME=directory,
            CREDENTIALS_DIRECTORY=directory,
            XDG_CONFIG_HOME=directory,
            XDG_DATA_HOME=directory,
            NODE_PATH=str(args.playwright_modules.resolve()),
            MISH_BROWSER_PATH=str(args.chromium.resolve()),
            MISH_TEST_CERT_SPKI=spki,
        )
        log_path = scratch / "process.log"
        with log_path.open("wb") as log:
            processes = []
            for command in (
                [args.relay.resolve(), "--config", scratch / "relay.toml"],
                [args.caddy.resolve(), "run", "--config", scratch / "Caddyfile", "--adapter", "caddyfile"],
            ):
                process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                           env=environment, cwd=scratch)
                processes.append(process)
                cleanup.callback(stop, process)
            try:
                wait_for_https(cert, edge_port, processes)
                subprocess.run(
                    [args.node, args.test_script, origin, EVENT_ID, str(expires_at)],
                    env=environment, check=True, timeout=150,
                )
            except Exception:
                print(log_path.read_text(errors="replace"), flush=True)
                raise
        print("Packaged browser passed room delivery, offline DM replay, and local-only access.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--relay", required=True, type=Path)
    parser.add_argument("--caddy", required=True, type=Path)
    parser.add_argument("--webroot", required=True, type=Path)
    parser.add_argument("--chromium", required=True, type=Path)
    parser.add_argument("--playwright-modules", required=True, type=Path)
    parser.add_argument("--test-script", required=True, type=Path)
    parser.add_argument("--node", default="node")
    parser.add_argument("--openssl", default="openssl")
    run(parser.parse_args())
