# BitChat Local Event builds

| Client | Source pin | Qualification |
| --- | --- | --- |
| Apple iOS and macOS | [BitChat v2.1.3](https://github.com/permissionlesstech/bitchat/tree/6ef4a260573d58ceb34b1b05806d1d78231b241c) | Event patch and native tests included. Build and device qualification pending. |
| Android | [BitChat Android v2.2.0](https://github.com/permissionlesstech/bitchat-android/tree/20501fdfe0d56c7705c377d4a263b01d8f38eeeb) | Event patch and native tests included. Build and device qualification pending. |
| Windows | [Witchat candidate](https://github.com/BarefootJoey/witchat/tree/905f17d322752554e077a5a0e774555c38417e50) | Local Event protocol tests passed on Linux. Windows build and device qualification pending. |
| Web | [BitChat In Browser candidate](https://github.com/stevemoraco/bitchat-in-browser/tree/b612d4a513ab9a585aa51a39a01076b06d2338c1) | Chromium passed the local TLS room and offline DM smoke test. Physical-site and cross-browser qualification pending. |

Use fresh checkouts for the event builds. From the Mish checkout, run:

```sh
git clone --branch v2.1.3 --depth 1 https://github.com/permissionlesstech/bitchat.git ../bitchat-event-apple
git clone --branch v2.2.0 --depth 1 https://github.com/permissionlesstech/bitchat-android.git ../bitchat-event-android
git clone https://github.com/BarefootJoey/witchat.git ../witchat-event
git -C ../witchat-event checkout --detach 905f17d322752554e077a5a0e774555c38417e50
clients/prepare-client apple ../bitchat-event-apple
clients/prepare-client android ../bitchat-event-android
clients/prepare-client witchat ../witchat-event
```

Build with the upstream Xcode schemes for iOS and macOS, or the Android Gradle
wrapper. These focused native tests exercise enrollment validation and signed
event generation and check that 160-byte ASCII, multibyte and JSON-escaped
inputs fit the 4 KiB admission limit. Android also checks the NIP-44 reference
vector and NIP-01 Unicode serialization. The preparation script installs a
shared [synthetic protocol fixture](fixtures/local-event-v1.json) for the native suites.
It contains signed room and authentication frames and a standard gift wrap with
160 bytes of plaintext, a fixed clock and a synthetic recipient key. The relay
admission policy and Windows client can use the same fixture clock to verify
the signed frames.

```sh
# From the Apple checkout
xcodebuild -project bitchat.xcodeproj -scheme 'bitchat (macOS)' \
  -only-testing:bitchatTests_macOS/LocalEventProfileTests test

# From the Android checkout, with the upstream Android SDK and JDK
./gradlew :app:testDebugUnitTest --tests com.bitchat.android.nostr.LocalEventNip17Test
./gradlew :app:assembleDebug

# From the Witchat checkout
cargo test --locked -p witchat-nostr local_event
cargo build --locked --release -p witchat-app
```

## Enrollment and messaging

Open **Settings → Local Event** in the BitChat menu and scan the operator QR
code. Confirm after checking the event ID, relay and expiry. Users can paste the
QR payload if the camera is unavailable. Local Event opens a direct connection
to the approved site relay after confirmation, using normal platform certificate
and hostname validation. Apple disables enrollment during Stealth Mode. Leaving
Local Event restores the regular BitChat network policy.

Share the displayed event DM public key with a recipient, or select the sender
of a signed room message to address a DM. An empty recipient sends to the room.
The event-specific key stays on the device and can receive waiting DMs after the
attendee rejoins with the same event ID. Event chat history stays in memory
during the session. The normal BitChat timeline and nearby radio channels belong
to the regular profile.

The gateway QR contains a versioned JSON object:

```json
{"type":"mish.local-event","version":1,"event_id":"camp-a","relay":"wss://gate-a.example/relay","expires_at":1796508000}
```

Room reads use kind `20000` filtered by `#t=["mish:<event_id>"]`. Private reads
start after a successful NIP-42 response to the relay's challenge and use kind
`1059` filtered by `#p=[your_hex_key]`. An acceptance indicator reflects the
local relay's `OK` reply. A recipient verifies delivery in their own timeline.

## Qualification and upstream changes

Use the patches as the basis for upstream Local Event proposals. The Apple
patch uses the existing camera scanner, Nostr signing implementation, standard
NIP-17 codec and network activation gate. The Android patch uses the existing
camera scanner, identity derivation and secp256k1 implementation, and adds a
standard NIP-44 gift-wrap path for the event profile. Keep NIP-42, exact
relay routing and safe return to the normal profile in both proposals.

On Windows, run `witchat.exe --local-event enrollment.png` from a terminal. You
can also pass the enrollment JSON file. Check the displayed event, relay and
expiry, then type `join`. Type a message to send to the room or use
`/dm <recipient key> <message>` to send privately. `/quit` ends the session.
This entry point initializes a separate local identity profile and opens one WSS
connection using the host's TLS trust roots. It shares the standard protocol
fixture with the other clients.

Capture a passing one-LAN trace using the signed native outputs from both event
builds. Check that the room arrives live in both directions. Hold the DM
recipient offline, send the encrypted DM, reconnect that recipient and verify
receipt. Check that a third key cannot subscribe to the DM, that both phones use
only the configured WSS relay while the event is open, that expiry stops the
connection, and that the normal profile recovers when it is selected again.
Repeat across the two radios with the WAN disconnected and direct phone BLE
disabled. Record device OS builds, source and patch digests, regional radio
settings, end-to-end latency, airtime and loss with synthetic data.
