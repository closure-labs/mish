{
  pkgs,
  lib,
  self,
  system,
}:
let
  evaluate =
    settings:
    (lib.nixosSystem {
      inherit system;
      modules = [
        self.nixosModules.mish
        {
          nixpkgs.overlays = [ self.overlays.default ];
          nixpkgs.config.allowUnfreePredicate = pkg: lib.getName pkg == "rns";
          system.stateVersion = "26.05";
          services.mish = settings;
        }
      ];
    }).config;
  settings = {
    enable = true;
    relay = {
      enable = true;
      eventId = "test-event";
      startsAt = 1800000000;
      address = "10.34.0.1";
      interface = "eth1";
      hostName = "mish.test";
      tls.certificateFile = "/run/secrets/event.pem";
      tls.keyFile = "/run/secrets/event-key.pem";
    };
  };
  legacy = evaluate { enable = true; };
  single = evaluate settings;
  radioSettings = lib.recursiveUpdate settings {
    relay.backhaul = {
      enable = true;
      peerIdentity = "123456789abcdef0123456789abcdef0";
      identityFile = "/run/secrets/identity";
      rnode = {
        device = "/dev/serial/by-id/event-rnode";
        frequency = 915000000;
        txPower = 10;
        shortAirtimePercent = 30;
        longAirtimePercent = 1.5;
      };
    };
  };
  radio = evaluate radioSettings;
  invalid = evaluate (
    lib.recursiveUpdate radioSettings {
      relay = {
        expiresAt = settings.relay.startsAt;
        tls.keyFile = "/nix/store/event-key.pem";
        backhaul.rnode.device = "/dev/ttyUSB0";
      };
    }
  );
  rejects = message: lib.any (a: !a.assertion && a.message == message) invalid.assertions;
in
assert legacy.services.mish.coordinator.enable && legacy.systemd.services ? mish-control;
assert !(single.services.mish.coordinator.enable || single.systemd.services ? mish-control);
assert single.services.mish.relay.expiresAt - settings.relay.startsAt == 28800;
assert single.networking.firewall.interfaces.eth1.allowedTCPPorts == [ 443 ];
assert single.systemd.services.mish-event-relay.serviceConfig.IPAddressAllow == "localhost";
assert !(single.systemd.services ? mish-event-radio);
assert
  radio.systemd.services.mish-event-radio.serviceConfig.DeviceAllow
  == [ "/dev/serial/by-id/event-rnode rw" ];
assert
  radio.systemd.services.mish-event-gateway.unitConfig.JoinsNamespaceOf == "mish-event-radio.service";
assert
  radio.systemd.services.mish-event-relay.serviceConfig.User
  != radio.systemd.services.mish-event-gateway.serviceConfig.User;
assert rejects "Mish event expiry must be after its start.";
assert rejects "Mish event TLS requires credential paths outside the Nix store.";
assert rejects "Mish event RNode must have an operator-selected /dev/serial/by-id path.";
pkgs.runCommand "mish-event-relay-config-check" { } ''touch "$out"''
