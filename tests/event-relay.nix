{ pkgs, self }:
let
  eventId = "mish-vm";
  hostName = "mish-event.test";
  eventStart = 1800000000;
  eventExpiry = eventStart + 600;
  wss = "wss://${hostName}/relay";
  python = pkgs.python3.withPackages (ps: [
    ps.coincurve
    ps.websockets
  ]);
  wire = "${python}/bin/python ${./event-relay-wire.py} ${wss} ${eventId} /run/event-ca.pem";
  lan = {
    virtualisation.cores = 1;
    virtualisation.restrictNetwork = true;
    virtualisation.interfaces.eventlan = {
      vlan = 17;
      assignIP = true;
    };
    services.timesyncd.enable = false;
    system.stateVersion = "26.05";
  };
in
pkgs.testers.nixosTest {
  name = "mish-event-relay";
  nodes = {
    client = {
      imports = [ lan ];
      networking.hosts."192.168.17.2" = [ hostName ];
      environment.systemPackages = [ pkgs.curl ];
    };

    gateway =
      { config, ... }:
      {
        imports = [
          lan
          self.nixosModules.mish
        ];
        services.mish.relay = {
          enable = true;
          inherit eventId hostName;
          interface = "eventlan";
          address = config.networking.primaryIPAddress;
          startsAt = eventStart;
          expiresAt = eventExpiry;
          tls = {
            certificateFile = "/run/test-event-certificate.pem";
            keyFile = "/run/test-event-key.pem";
          };
        };
        environment.systemPackages = [
          pkgs.curl
          pkgs.openssl
        ];
        virtualisation.memorySize = 1024;
      };
  };

  testScript = ''
    import json
    import shlex

    start_all()
    gateway.wait_for_unit("network.target")
    client.wait_for_unit("network.target")
    gateway.succeed("date -s @${toString (eventStart - 30)}")
    gateway.fail("mish-event start")
    gateway.succeed("! mountpoint -q /run/mish-event")

    gateway.succeed("date -s @${toString (eventStart + 2)}")
    gateway.succeed(
        "umask 077; openssl req -x509 -newkey rsa:2048 -noenc -days 1 "
        "-subj /CN=${hostName} -addext subjectAltName=DNS:${hostName} "
        "-keyout /run/test-event-key.pem -out /run/test-event-certificate.pem"
    )
    ca = gateway.succeed("cat /run/test-event-certificate.pem")
    client.succeed("date -s @" + gateway.succeed("date +%s").strip())
    client.succeed("printf %s " + shlex.quote(ca) + " > /run/event-ca.pem")
    gateway.wait_until_succeeds("ip -4 address show dev eventlan | grep -F '192.168.17.2/'")

    report = json.loads(gateway.succeed("mish-event preflight --json"))
    assert report["ok"], report
    assert report["event_id"] == "${eventId}"
    assert report["backhaul"] is None
    gateway.succeed("! mountpoint -q /run/mish-event")
    gateway.fail("mish-event radio-status")

    enrollment = json.loads(gateway.succeed("mish-event enroll --json"))
    assert enrollment == {
        "type": "mish.local-event",
        "version": 1,
        "event_id": "${eventId}",
        "expires_at": ${toString eventExpiry},
        "relay": "${wss}",
    }
    gateway.succeed("mish-event start")
    gateway.wait_for_unit("mish-event-edge.service")
    gateway.wait_for_unit("mish-event-relay.service")
    client.wait_until_succeeds("curl -fsS --max-time 2 --cacert /run/event-ca.pem https://${hostName}/relay")
    gateway.succeed("test $(findmnt -n -o FSTYPE /run/mish-event) = tmpfs")
    gateway.succeed("ss -H -ltn 'sport = :7684' | grep '127.0.0.1:7684'")
    client.fail("curl -sS --max-time 2 http://${hostName}:7684/")
    client.fail("curl -sS --max-time 2 https://${hostName}/relay")
    client.fail("curl -sS --max-time 2 --cacert /run/event-ca.pem https://192.168.17.2/relay")
    gateway.fail("runuser -u nobody -- curl -fsS --unix-socket /run/mish-event/hook/gateway.sock http://localhost/status")
    client.succeed("${wire} --check-web")
    status = json.loads(gateway.succeed("mish-event status --json"))
    assert status["event"] == enrollment
    assert status["unit"]["ActiveState"] == "active"
    assert status["relay"]["active"] is True
    assert status["backhaul"] is None

    gateway.succeed("mish-event reset")
    gateway.succeed("! mountpoint -q /run/mish-event")
    stopped = json.loads(gateway.succeed("mish-event status --json"))
    assert stopped["unit"]["ActiveState"] == "inactive"
    assert stopped["relay"] is None and stopped["backhaul"] is None
    gateway.succeed("mish-event start")
    gateway.wait_for_unit("mish-event-edge.service")
    client.wait_until_succeeds("curl -fsS --max-time 2 --cacert /run/event-ca.pem https://${hostName}/relay")
    client.succeed("${wire} --empty")

    gateway.succeed("date -s @${toString (eventExpiry + 2)}")
    gateway.wait_until_succeeds("! mountpoint -q /run/mish-event")
    gateway.fail("mish-event start")
    client.fail("curl -sS --max-time 2 --cacert /run/event-ca.pem https://${hostName}/relay")
  '';
}
