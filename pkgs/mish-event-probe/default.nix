{ python3, writeShellScriptBin }:
let
  python = python3.withPackages (ps: [
    ps.coincurve
    ps.cryptography
    ps.websockets
  ]);
in
writeShellScriptBin "mish-event-probe" ''
  exec ${python}/bin/python ${../../apps/mish-event/field_probe.py} "$@"
''
