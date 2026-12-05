{ pkgs }:
pkgs.runCommand "mish-event-web-check"
  {
    nativeBuildInputs = [ pkgs.python3 ];
  }
  ''
    # Nixpkgs exposes playwright-core directly. The upstream browser test
    # imports the public playwright module name, so expose the pinned driver
    # at that name without pulling or installing npm dependencies at runtime.
    mkdir -p "$TMPDIR/node_modules"
    ln -s ${pkgs.playwright-driver} "$TMPDIR/node_modules/playwright"
    python3 ${../.github/scripts/test-event-web.py} \
      --relay ${pkgs.mish-event-relay}/bin/nostr-rs-relay \
      --caddy ${pkgs.caddy}/bin/caddy \
      --webroot ${pkgs.mish-event-web} \
      --node ${pkgs.nodejs_24}/bin/node \
      --chromium ${pkgs.chromium}/bin/chromium \
      --playwright-modules "$TMPDIR/node_modules" \
      --openssl ${pkgs.openssl}/bin/openssl \
      --test-script ${../tests/event-web.cjs}
    touch "$out"
  ''
