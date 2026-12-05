{ python3, writeShellScriptBin }:
let
  python = python3.withPackages (ps: [ ps.rns ]);
in
writeShellScriptBin "mish-event-gateway" ''
  exec ${python}/bin/python ${../../apps/mish-event/gateway.py} "$@"
''
