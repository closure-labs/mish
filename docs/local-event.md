# Mish Local Event

Mish runs a signed Nostr relay for a single event room and a NIP-17 private inbox for each client. An event build connects only to its enrolled site through trusted WSS. Two gateways can transfer accepted signed events over a separately provisioned Reticulum link. Private keys stay in the clients.

## Provision a site

1. Import `nixosModules.mish` and configure `services.mish.relay` using [the gateway example](../examples/local-event-gateway.nix). Use the same event ID, start and expiry at both sites. The default expiry is eight hours after `startsAt`. Both timestamps use Unix seconds. Set the gateways and phones to the correct time before disconnecting the WAN. Live room messages are subject to the forwarding window and the relay's clock-skew check.
2. Put the Wi-Fi access point and the configured gateway interface on an isolated event LAN. Give each gateway a private IPv4 address and set local DNS so that its TLS name resolves to that address. Set the certificate chain and key references to runtime files. Connect with the configured DNS name and a certificate chain the clients already trust. Include the complete chain if clients will be unable to fetch intermediates offline.
3. Run `sudo mish-event preflight` to check the event window, interface address, TLS certificate and key, and any configured RNode and Reticulum identity. Run `sudo mish-event start` when the event opens. Generate the QR with `mish-event enroll`, or use `mish-event enroll --json` for the exact QR payload. The QR contains the event ID, expiry and public relay address. The event build asks the attendee to confirm the import. For the browser candidate, open the event gateway's HTTPS page, import the QR and confirm the connection. The gateway serves the pinned static bundle on the same origin.
4. Run `sudo mish-event status` to see the relay and bridge counters, or `sudo mish-event status --json` to save a timestamped snapshot. Run `sudo mish-event stop` to close the event early. `sudo mish-event reset` also checks that the event mount has been released. The units stop at the configured expiry and discard the event's databases and queues. An operator can start a fresh session with the configured event ID until that expiry. Use a new event ID for a new event.

`services.mish.relay.enable` makes the legacy coordinator opt-in on that host. `services.mish.coordinator.enable` selects it explicitly when needed. The event units install separately from the coordinator's data directory. The example starts with the single-LAN relay and leaves radio transmission disabled.

The enrollment wire format is UTF-8 JSON.

```json
{"type":"mish.local-event","version":1,"event_id":"winter-2026","relay":"wss://site-a.event.example.org/relay","expires_at":1796670000}
```

## Provision the backhaul

Use one supported USB RNode per gateway. Create each gateway's Reticulum identity using the pinned gateway package. Keep the resulting private file at the runtime path used by `backhaul.identityFile`. The command prints the public identity hash. Put each site's hash in the other site's `backhaul.peerIdentity`.

```sh
sudo mish-event-gateway --make-identity /var/lib/mish-credentials/rns-identity
```

Build `path:.#mish-event-gateway` before departure if the deployment has yet to install the gateway executable. Set `backhaul.rnode.device` to the exact `/dev/serial/by-id` link. Configure both radios for the selected regional profile and set the short and long airtime percentages before enabling the backhaul. Set `backhaul.enable = true` and rebuild the gateway. The event `rnsd` unit owns the serial device. Its local socket and the gateway share an isolated namespace, and the Reticulum link authorizes the configured peer identity.

Save a preflight report at each site before starting the event. Bring the reports together to check that the sites share an event window and compatible LoRa parameters, and that each site has approved the other's Reticulum identity.

```sh
# Run on site A and repeat on site B, saving site-b.json there.
sudo mish-event preflight --json > site-a.json

# Run from either gateway once both reports are available.
mish-event compare-sites site-a.json site-b.json
```

The preflight reads files and local interface metadata. The radio starts when the operator starts the event. After startup, `sudo mish-event radio-status` reads the running daemon's RNode statistics and returns a JSON sample with available byte counters and airtime and channel load over the last 15 seconds and hour. Use this together with `sudo mish-event status --json` before and after each physical test batch.

Public room notes use Nostr kind `20000` with tag `t=mish:<event-id>` and are live for up to 60 seconds. Private text uses randomized NIP-17 kind `1059` gift wraps. The relay admits signed events up to 4 KiB and serves gift wraps only to the authenticated recipient. The opaque body can wait for an offline recipient until event expiry. Clients cap plaintext at 160 UTF-8 bytes. The relay keeps the accepted-event feed private and atomically records local acceptance with the feed state. The bridge validates the peer, and the remote relay revalidates the original signature and policy. A full queue defers encrypted DM forwarding and can cause new admissions to be rejected. Old public notes expire from the feed and bridge queue.

- **Relay acceptance** is the Nostr `OK` response or the corresponding local acceptance counter.
- **Peer receipt** is the other gateway's acknowledgement after relay admission. `peer_transfers_since_start` counts attempts, retries, timeouts and other interruptions. Its latency samples measure the interval between the first transmission attempt and the peer's acknowledgement. The counters and latency aggregates reset when the bridge process restarts.
- **Client delivery** is the receiving client's display of the message. Relay status can count live and replay writes to client sockets. A socket write does not confirm that a person read the message.

## Qualification

- Build the native profiles from [the pinned client patches](../clients/). Keep Apple and Android in the foreground for the first trials. macOS, Windows and the browser need the same room and DM checks before they can be listed as supported.
- Start with one isolated LAN. Verify signed room text and encrypted DMs with at least three clients, including an unrelated authenticated client that cannot read the DM. Disconnect the recipient before sending a DM and verify replay after they reconnect. Reconnect a room subscriber and verify that it receives only new room text.
- GitHub's **Checks** workflow runs the Linux configuration, gateway and relay checks. The x86 job verifies the local web assets over trusted HTTPS, exercises signed room and DM traffic over WSS from the terminal, and runs the real two-site simulated link. The separate client workflow runs when native client inputs change or when dispatched. For optional browser qualification, use `node tests/event-web.cjs HTTPS_ORIGIN EVENT_ID EXPIRY_EPOCH` with Playwright, Chromium and a certificate you trust for the test origin.
- To test the complete simulated backhaul with the real patched relays, run `python3 tests/event-backhaul.py /path/to/nostr-rs-relay` with Reticulum 1.2.9, `coincurve` and `websockets` installed. The test uses loopback transport and exercises bidirectional signed traffic and event expiry.
- For the physical run, isolate the two LANs, disconnect WAN, and prevent direct phone-to-phone BLE with distance or shielding. With two USB RNodes and foreground iOS and Android, send a room note and a DM both ways and repeat with the recipient offline. Observe relay acceptance, peer receipt and client display independently. Record attempts, delivered count, latency to peer and client, and radio airtime on the exact regional profile. Verify no public-relay traffic and a clean reset. Repeat the message flows for each additional client platform.

The BLE and flashing milestones follow physical USB qualification. A Linux BlueZ peer needs active BitChat GATT interoperability with foreground phones before locked-screen experiments. Bench-test Bitle separately on its documented board. A stock RNode is the modem in this setup. An operator flashing workflow depends on a qualified board, a pinned firmware digest, exclusive serial ownership during `rnodeconf`, and firmware and parameter readback before transmit. Host Bluetooth and Wi-Fi modem links and chipset-specific expansion cards each need independent qualification.
