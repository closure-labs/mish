{ inputs }:
let
  inherit (inputs) self nixpkgs;
  lib = nixpkgs.lib;
  systems = [
    "aarch64-darwin"
    "x86_64-linux"
    "aarch64-linux"
  ];
  linuxSystems = [
    "x86_64-linux"
    "aarch64-linux"
  ];
  overlay = final: _prev: {
    mish-control = final.callPackage ../pkgs/mish-control { };
    mish-event-relay = final.callPackage ../pkgs/mish-event-relay { };
    mish-event-gateway = final.callPackage ../pkgs/mish-event-gateway { };
    mish-event-probe = final.callPackage ../pkgs/mish-event-probe { };
    mish-event-web = final.callPackage ../pkgs/mish-event-web { };
    supply-drop-bbs = final.callPackage ../pkgs/supply-drop-bbs { };
    retibbs = final.callPackage ../pkgs/retibbs { };
  };
  pkgsFor =
    system:
    import nixpkgs {
      inherit system;
      overlays = [ overlay ];
      config.allowUnfreePredicate =
        pkg:
        builtins.elem (lib.getName pkg) [
          "supply-drop-bbs"
          "rns"
          "lxmf"
        ];
    };
in
{
  inherit
    self
    lib
    systems
    linuxSystems
    overlay
    pkgsFor
    ;
  forAllSystems = lib.genAttrs systems;
}
