{
  fetchFromGitHub,
  lib,
  openssl,
  pkg-config,
  protobuf,
  rustPlatform,
}:
rustPlatform.buildRustPackage {
  pname = "mish-event-relay";
  version = "0.9.0";

  src = fetchFromGitHub {
    owner = "scsibug";
    repo = "nostr-rs-relay";
    rev = "ff65ec2acd781150a585a78e1c60b0cdb104698e";
    hash = "sha256-MS5jgUh9aLAFr4Nnf3Wid+ki0PTfsyob3r16/EXYZ7E=";
  };
  cargoHash = "sha256-hrq9EEUot9painlXVGjIh+NMlrH4iRQ28U3PLGnvYsw=";
  patches = [ ../../apps/mish-event/relay.patch ];

  buildInputs = [ openssl ];
  nativeBuildInputs = [
    pkg-config
    protobuf
  ];

  meta = {
    description = "Mish event policy and gateway hook for nostr-rs-relay";
    license = lib.licenses.mit;
    mainProgram = "nostr-rs-relay";
    platforms = lib.platforms.linux;
  };
}
