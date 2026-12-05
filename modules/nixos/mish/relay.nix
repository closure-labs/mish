{
  config,
  lib,
  pkgs,
  utils,
  ...
}:
let
  cfg = config.services.mish.relay;
  inherit (cfg) backhaul;
  inherit (backhaul) rnode;
  eventPath = "/run/mish-event";
  hookPath = "${eventPath}/hook/gateway.sock";
  eventMount = "${utils.escapeSystemdPath eventPath}.mount";
  target = "mish-event.target";
  unitBase = {
    partOf = [ target ];
    requires = [ "mish-event-prepare.service" ];
    after = [ "mish-event-prepare.service" ];
  };
  hardened = {
    Restart = "on-failure";
    RestartSec = "2s";
    UMask = "0077";
    NoNewPrivileges = true;
    PrivateTmp = true;
    ProtectHome = true;
    ProtectSystem = "strict";
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectControlGroups = true;
    RestrictSUIDSGID = true;
    MemorySwapMax = 0;
  };
  runtimeFile =
    value: builtins.match "/[-A-Za-z0-9_./]+" value != null && !lib.hasPrefix "/nix/store/" value;
  dnsName =
    name:
    builtins.stringLength name <= 253
    && lib.all (label: builtins.match "[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?" label != null) (
      lib.splitString "." name
    );
  privateIPv4 =
    address:
    let
      octets = lib.splitString "." address;
      valid = octet: builtins.match "(0|[1-9][0-9]{0,2})" octet != null && lib.toInt octet <= 255;
    in
    builtins.length octets == 4
    && lib.all valid octets
    && (
      builtins.elemAt octets 0 == "10"
      || lib.hasPrefix "192.168." address
      || (
        builtins.elemAt octets 0 == "172"
        && lib.toInt (builtins.elemAt octets 1) >= 16
        && lib.toInt (builtins.elemAt octets 1) <= 31
      )
    );
  site = "${cfg.hostName}${lib.optionalString (cfg.port != 443) ":${toString cfg.port}"}";
  relayUrl = "wss://${site}/relay";
  relayConfig = (pkgs.formats.toml { }).generate "mish-event-relay.toml" {
    info = {
      name = "Mish event relay";
      relay_url = relayUrl;
    };
    network = {
      address = "127.0.0.1";
      port = cfg.backendPort;
    };
    database = {
      engine = "sqlite";
      data_directory = "${eventPath}/relay";
      min_conn = 1;
      max_conn = 2;
    };
    authorization = {
      nip42_auth = true;
      nip42_dms = true;
    };
    options.reject_future_seconds = 1800;
    limits = {
      event_kind_allowlist = [
        1059
        20000
      ];
      max_event_bytes = 8192;
      max_ws_message_bytes = 8192;
      max_ws_frame_bytes = 8192;
      broadcast_buffer = 128;
      event_persist_buffer = 256;
      messages_per_sec = 20;
      subscriptions_per_min = 60;
    };
    mish_event = {
      event_id = cfg.eventId;
      starts_at = cfg.startsAt;
      expires_at = cfg.expiresAt;
      socket_path = hookPath;
      live_window_seconds = 60;
      feed_limit = backhaul.queueEvents;
      event_limit = 4096;
      bridge_enabled = backhaul.enable;
    };
  };
  edgeConfig = pkgs.writeText "mish-event.Caddyfile" ''
    {
      admin off
      persist_config off
      auto_https off
      ocsp_stapling off
      servers {
        protocols h1 h2
      }
    }
    https://${cfg.hostName}:${toString cfg.port} {
      bind ${cfg.address}
      tls "{$CREDENTIALS_DIRECTORY}/certificate" "{$CREDENTIALS_DIRECTORY}/private-key"
      handle /relay {
        rewrite * /
        reverse_proxy 127.0.0.1:${toString cfg.backendPort}
      }
      ${lib.optionalString (cfg.webRoot != null) ''
        handle {
          root * ${cfg.webRoot}
          header Content-Security-Policy "connect-src 'self' ${relayUrl}; object-src 'none'; base-uri 'self'"
          file_server
        }
      ''}
      ${lib.optionalString (cfg.webRoot == null) ''
        handle {
          respond 404
        }
      ''}
    }
  '';
  enrollment = pkgs.writeText "mish-event-enrollment.json" (
    builtins.toJSON {
      type = "mish.local-event";
      version = 1;
      event_id = cfg.eventId;
      expires_at = cfg.expiresAt;
      relay = relayUrl;
    }
  );
  preflightConfig = pkgs.writeText "mish-event-preflight.json" (
    builtins.toJSON {
      event_id = cfg.eventId;
      starts_at = cfg.startsAt;
      expires_at = cfg.expiresAt;
      relay_url = relayUrl;
      inherit (cfg) address interface;
      certificate_file = cfg.tls.certificateFile;
      key_file = cfg.tls.keyFile;
      backhaul =
        if backhaul.enable then
          {
            inherit (rnode) device;
            identity_file = backhaul.identityFile;
            peer_identity = backhaul.peerIdentity;
            frequency_hz = rnode.frequency;
            bandwidth_hz = rnode.bandwidth;
            spreading_factor = rnode.spreadingFactor;
            coding_rate = rnode.codingRate;
            tx_power_dbm = rnode.txPower;
            short_airtime_percent = rnode.shortAirtimePercent;
            long_airtime_percent = rnode.longAirtimePercent;
          }
        else
          null;
    }
  );
  operatorPython = pkgs.python3.withPackages (ps: [ ps.cryptography ]);
  preflight = pkgs.writeShellScript "mish-event-preflight" ''
    exec ${operatorPython}/bin/python ${../../../apps/mish-event/preflight.py} "$@"
  '';
  radioStatus = pkgs.writeShellScript "mish-event-radio-status" ''
    exec ${pkgs.python3}/bin/python ${../../../apps/mish-event/radio_status.py} "$@"
  '';
  operator = pkgs.writeShellApplication {
    name = "mish-event";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.curl
      pkgs.iproute2
      pkgs.jq
      pkgs.qrencode
      pkgs.systemd
      pkgs.util-linux
    ]
    ++ lib.optional backhaul.enable cfg.gatewayPackage;
    runtimeEnv = {
      MISH_EVENT_ENROLLMENT = toString enrollment;
      MISH_EVENT_MOUNT_UNIT = eventMount;
      MISH_EVENT_PREFLIGHT = toString preflight;
      MISH_EVENT_PREFLIGHT_CONFIG = toString preflightConfig;
    }
    // lib.optionalAttrs backhaul.enable {
      MISH_EVENT_RADIO_STATUS = toString radioStatus;
      MISH_EVENT_RADIO_CONFIG = "${eventPath}/gateway/reticulum/config";
    };
    text = builtins.readFile ../../../apps/mish-event/operator.sh;
  };
  # Like the existing Mish radio provider, rnsd is the single owner of the USB
  # serial device. The isolated client config only connects to its local socket.
  sharedReticulum = ''
    [reticulum]
      enable_transport = no
      share_instance = yes
      shared_instance_type = unix
      instance_name = mish-event
    [logging]
      loglevel = 2
    [interfaces]
  '';
  radioConfig = pkgs.writeText "mish-event-rnsd-config" (
    sharedReticulum
    + ''
      [[Event RNode]]
        type = RNodeInterface
        enabled = yes
        mode = full
        port = ${rnode.device}
        frequency = ${toString rnode.frequency}
        bandwidth = ${toString rnode.bandwidth}
        txpower = ${toString rnode.txPower}
        spreadingfactor = ${toString rnode.spreadingFactor}
        codingrate = ${toString rnode.codingRate}
        airtime_limit_short = ${toString rnode.shortAirtimePercent}
        airtime_limit_long = ${toString rnode.longAirtimePercent}
    ''
  );
  radioClientConfig = pkgs.writeText "mish-event-rns-client-config" sharedReticulum;
  gatewayConfig = pkgs.writeText "mish-event-gateway.json" (
    builtins.toJSON {
      event_id = cfg.eventId;
      expires_at = cfg.expiresAt;
      reticulum_config_dir = "${eventPath}/gateway/reticulum";
      relay_socket = hookPath;
      state_dir = "${eventPath}/gateway";
      peer_identity = backhaul.peerIdentity;
      queue_events = backhaul.queueEvents;
      room_live_seconds = 60;
      wire_bytes_per_minute = backhaul.wireBytesPerMinute;
      resource_timeout_seconds = backhaul.resourceTimeoutSeconds;
    }
  );
  gatewayCommand = pkgs.writeShellScript "mish-event-gateway-start" ''
    set -eu
    ${pkgs.jq}/bin/jq --arg path "$CREDENTIALS_DIRECTORY/rns-identity" \
      '.identity_path = $path' ${gatewayConfig} > ${eventPath}/gateway/config.json
    exec ${cfg.gatewayPackage}/bin/mish-event-gateway --config ${eventPath}/gateway/config.json
  '';
in
{
  options.services.mish.relay = with lib; {
    enable = mkEnableOption "Mish Local Event BitChat relay";
    eventId = mkOption {
      type = types.str;
      description = "Shared event slug for the enrollment profile, room tag and backhaul.";
      example = "winter-2026";
    };
    startsAt = mkOption {
      type = types.ints.positive;
      description = "Absolute event start in Unix seconds.";
    };
    expiresAt = mkOption {
      type = types.ints.positive;
      default = cfg.startsAt + 8 * 60 * 60;
      defaultText = literalExpression "config.services.mish.relay.startsAt + 8 * 60 * 60";
      description = "Absolute event expiry in Unix seconds.";
    };
    hostName = mkOption {
      type = types.str;
      description = "TLS certificate DNS name resolved by the event network to the event address.";
    };
    interface = mkOption {
      type = types.str;
      description = "Event-facing interface for the WSS firewall rule.";
    };
    address = mkOption {
      type = types.str;
      description = "Static private IPv4 address assigned to the event interface.";
      example = "10.34.0.1";
    };
    port = mkOption {
      type = types.port;
      default = 443;
      description = "HTTPS and WSS port on the event interface.";
    };
    backendPort = mkOption {
      type = types.port;
      default = 7684;
      description = "Loopback port for nostr-rs-relay.";
    };
    tls = {
      certificateFile = mkOption {
        type = types.str;
        description = "Runtime path to a PEM certificate and chain trusted by event clients.";
      };
      keyFile = mkOption {
        type = types.str;
        description = "Runtime path to the PEM private key loaded as a systemd credential.";
      };
    };
    webRoot = mkOption {
      type = types.nullOr types.package;
      default = pkgs.callPackage ../../../pkgs/mish-event-web { };
      defaultText = literalExpression "pkgs.mish-event-web";
      description = "Packaged local web client with index.html at its root; set to null to disable web enrollment.";
    };
    package = mkOption {
      type = types.package;
      default = pkgs.callPackage ../../../pkgs/mish-event-relay { };
      defaultText = literalExpression "pkgs.mish-event-relay";
      description = "Nostr relay package with the Mish event patch.";
    };
    gatewayPackage = mkOption {
      type = types.package;
      default = pkgs.callPackage ../../../pkgs/mish-event-gateway { };
      defaultText = literalExpression "pkgs.mish-event-gateway";
      description = "Reticulum event gateway package.";
    };
    backhaul = {
      enable = mkEnableOption "the isolated Reticulum USB RNode backhaul";
      package = mkOption {
        type = types.package;
        default = pkgs.rns;
        description = "Reticulum package providing rnsd.";
      };
      peerIdentity = mkOption {
        type = types.str;
        description = "The other site's approved Reticulum identity hash, in lowercase hexadecimal.";
      };
      identityFile = mkOption {
        type = types.str;
        description = "Runtime path to this gateway's Reticulum private identity.";
      };
      queueEvents = mkOption {
        type = types.ints.between 1 512;
        default = 128;
        description = "Maximum accepted feed and gateway queue entries at each stage.";
      };
      wireBytesPerMinute = mkOption {
        type = types.ints.between 1024 60000;
        default = 4096;
        description = "Gateway budget for offered Resource payload bytes per minute.";
      };
      resourceTimeoutSeconds = mkOption {
        type = types.ints.between 5 120;
        default = 35;
        description = "Time limit in seconds on an individual Reticulum Resource attempt.";
      };
      rnode = {
        device = mkOption {
          type = types.str;
          description = "Qualified USB RNode stable /dev/serial/by-id device path.";
        };
        frequency = mkOption {
          type = types.ints.positive;
          description = "Operator-selected center frequency in Hz for the regional radio profile.";
        };
        bandwidth = mkOption {
          type = types.ints.positive;
          default = 125000;
          description = "RNode bandwidth in Hz.";
        };
        txPower = mkOption {
          type = types.ints.between 0 22;
          description = "Operator-selected RNode output power in dBm.";
        };
        spreadingFactor = mkOption {
          type = types.ints.between 5 12;
          default = 7;
          description = "LoRa spreading factor.";
        };
        codingRate = mkOption {
          type = types.ints.between 5 8;
          default = 5;
          description = "LoRa coding rate denominator.";
        };
        shortAirtimePercent = mkOption {
          type = types.numbers.between 0.01 100;
          description = "RNode short-term airtime limit as a percentage.";
        };
        longAirtimePercent = mkOption {
          type = types.numbers.between 0.01 100;
          description = "RNode long-term airtime limit as a percentage.";
        };
      };
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = builtins.match "[a-z0-9][a-z0-9-]{0,62}" cfg.eventId != null;
        message = "Mish event ID must be a 1 to 63 character lowercase slug.";
      }
      {
        assertion = cfg.expiresAt > cfg.startsAt;
        message = "Mish event expiry must be after its start.";
      }
      {
        assertion =
          dnsName cfg.hostName
          && privateIPv4 cfg.address
          && builtins.match "[a-zA-Z0-9_.-]{1,15}" cfg.interface != null
          && cfg.interface != "lo";
        message = "Mish event access requires a DNS hostname, a private IPv4 address and a dedicated event interface.";
      }
      {
        assertion = cfg.port > 0 && cfg.backendPort > 0 && cfg.port != cfg.backendPort;
        message = "Mish event edge and backend require distinct nonzero ports.";
      }
      {
        assertion = lib.all runtimeFile [
          cfg.tls.certificateFile
          cfg.tls.keyFile
        ];
        message = "Mish event TLS requires credential paths outside the Nix store.";
      }
      {
        assertion =
          !(
            config.services.mish.coordinator.enable
            && config.services.mish.localAccess.enable
            && cfg.port == 443
          );
        message = "The legacy coordinator HTTPS listener and the Mish event listener must use distinct ports.";
      }
    ]
    ++ lib.optionals backhaul.enable [
      {
        assertion =
          builtins.match "[0-9a-f]{32}" backhaul.peerIdentity != null && runtimeFile backhaul.identityFile;
        message = "Mish event backhaul requires a single approved peer identity hash and a private identity credential outside the Nix store.";
      }
      {
        assertion =
          builtins.match "/dev/serial/by-id/[-A-Za-z0-9_.:+]+" rnode.device != null
          && !lib.hasInfix "REPLACE-WITH" rnode.device;
        message = "Mish event RNode must have an operator-selected /dev/serial/by-id path.";
      }
    ];

    environment.systemPackages = [ operator ] ++ lib.optional backhaul.enable cfg.gatewayPackage;
    networking.firewall.interfaces.${cfg.interface}.allowedTCPPorts = [ cfg.port ];
    services.mesh-services.reservedDevices = lib.optional backhaul.enable rnode.device;

    users.groups =
      lib.genAttrs [ "mish-event-relay" "mish-event-bridge" "mish-event-edge" ] (_: { })
      // lib.optionalAttrs backhaul.enable { mish-event-radio = { }; };
    users.users.mish-event-relay = {
      isSystemUser = true;
      group = "mish-event-relay";
      extraGroups = [ "mish-event-bridge" ];
    };
    users.users.mish-event-edge = {
      isSystemUser = true;
      group = "mish-event-edge";
    };
    users.users.mish-event-bridge = lib.mkIf backhaul.enable {
      isSystemUser = true;
      group = "mish-event-bridge";
    };
    users.users.mish-event-radio = lib.mkIf backhaul.enable {
      isSystemUser = true;
      group = "mish-event-radio";
      extraGroups = [ "dialout" ];
    };

    systemd.targets.mish-event = {
      description = "Mish Local Event relay and backhaul";
      requires = [
        "mish-event-edge.service"
        "mish-event-relay.service"
        "mish-event-expiry.timer"
      ];
      wants = lib.optionals backhaul.enable [
        "mish-event-radio.service"
        "mish-event-gateway.service"
      ];
    };
    systemd.mounts = [
      {
        description = "Bounded volatile Mish event storage";
        what = "tmpfs";
        where = eventPath;
        type = "tmpfs";
        options = "size=32M,nr_inodes=4096,mode=0755,nosuid,nodev,noexec,noswap";
        partOf = [ target ];
        requires = [ "mish-event-window.service" ];
        after = [ "mish-event-window.service" ];
      }
    ];
    systemd.services.mish-event-window = {
      description = "Check the Mish event window before mounting event storage";
      partOf = [ target ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        now=$(${pkgs.coreutils}/bin/date +%s)
        if (( now < ${toString cfg.startsAt} || now >= ${toString cfg.expiresAt} )); then
          echo 'The configured Mish event window is closed.' >&2
          exit 1
        fi
      '';
    };
    systemd.services.mish-event-prepare = {
      description = "Prepare private Mish event state";
      partOf = [ target ];
      requires = [ eventMount ];
      after = [ eventMount ];
      path = [
        pkgs.coreutils
        pkgs.gnused
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        install -d -m 0700 -o mish-event-relay -g mish-event-relay ${eventPath}/relay
        install -d -m 2750 -o mish-event-relay -g mish-event-bridge ${eventPath}/hook
        chmod 2750 ${eventPath}/hook
        install -d -m 0700 -o mish-event-edge -g mish-event-edge ${eventPath}/edge
        ${lib.optionalString backhaul.enable ''
          umask 077
          rpc_key=$(od -An -v -tx1 -N32 /dev/urandom | tr -d ' \n')
          install -d -m 0700 -o mish-event-radio -g mish-event-radio ${eventPath}/radio
          sed "/^\[logging\]/i\  rpc_key = $rpc_key" ${radioConfig} > ${eventPath}/radio/config
          chown mish-event-radio:mish-event-radio ${eventPath}/radio/config
          install -d -m 0700 -o mish-event-bridge -g mish-event-bridge ${eventPath}/gateway ${eventPath}/gateway/reticulum
          sed "/^\[logging\]/i\  rpc_key = $rpc_key" ${radioClientConfig} > ${eventPath}/gateway/reticulum/config
          chown mish-event-bridge:mish-event-bridge ${eventPath}/gateway/reticulum/config
        ''}
      '';
    };
    systemd.services.mish-event-relay = unitBase // {
      description = "Mish event nostr-rs-relay";
      serviceConfig = hardened // {
        User = "mish-event-relay";
        Group = "mish-event-relay";
        ExecStart = "${cfg.package}/bin/nostr-rs-relay --config ${relayConfig}";
        WorkingDirectory = "${eventPath}/relay";
        ReadWritePaths = [
          "${eventPath}/relay"
          "${eventPath}/hook"
        ];
        IPAddressDeny = "any";
        IPAddressAllow = "localhost";
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_INET"
          "AF_INET6"
        ];
        MemoryMax = "192M";
        StandardOutput = "null";
        StandardError = "null";
      };
    };
    systemd.services.mish-event-edge = unitBase // {
      description = "Mish event Caddy TLS edge";
      requires = unitBase.requires ++ [ "mish-event-relay.service" ];
      wants = [ "network-online.target" ];
      after = unitBase.after ++ [
        "mish-event-relay.service"
        "network-online.target"
      ];
      environment = {
        XDG_CONFIG_HOME = "${eventPath}/edge";
        XDG_DATA_HOME = "${eventPath}/edge";
      };
      serviceConfig = hardened // {
        User = "mish-event-edge";
        Group = "mish-event-edge";
        ExecStart = "${pkgs.caddy}/bin/caddy run --config ${edgeConfig} --adapter caddyfile";
        LoadCredential = [
          "certificate:${cfg.tls.certificateFile}"
          "private-key:${cfg.tls.keyFile}"
        ];
        ReadWritePaths = [ "${eventPath}/edge" ];
        AmbientCapabilities = [ "CAP_NET_BIND_SERVICE" ];
        CapabilityBoundingSet = [ "CAP_NET_BIND_SERVICE" ];
        IPAddressDeny = "any";
        IPAddressAllow = [
          "localhost"
          "10.0.0.0/8"
          "172.16.0.0/12"
          "192.168.0.0/16"
        ];
        MemoryMax = "192M";
      };
    };
    systemd.services.mish-event-radio = lib.mkIf backhaul.enable (
      unitBase
      // {
        description = "Isolated Mish event Reticulum RNode";
        serviceConfig = hardened // {
          User = "mish-event-radio";
          Group = "mish-event-radio";
          ExecStart = "${backhaul.package}/bin/rnsd --config ${eventPath}/radio --service";
          WorkingDirectory = "${eventPath}/radio";
          ReadWritePaths = [ "${eventPath}/radio" ];
          DevicePolicy = "closed";
          DeviceAllow = [ "${rnode.device} rw" ];
          PrivateNetwork = true;
          RestrictAddressFamilies = [ "AF_UNIX" ];
          MemoryMax = "192M";
        };
      }
    );
    systemd.services.mish-event-gateway = lib.mkIf backhaul.enable (
      unitBase
      // {
        description = "Mish event peer gateway";
        wants = [ "mish-event-radio.service" ];
        partOf = unitBase.partOf ++ [ "mish-event-radio.service" ];
        after = unitBase.after ++ [
          "mish-event-radio.service"
          "mish-event-relay.service"
        ];
        unitConfig.JoinsNamespaceOf = "mish-event-radio.service";
        serviceConfig = hardened // {
          User = "mish-event-bridge";
          Group = "mish-event-bridge";
          ExecStart = toString gatewayCommand;
          LoadCredential = [ "rns-identity:${backhaul.identityFile}" ];
          ReadWritePaths = [ "${eventPath}/gateway" ];
          PrivateNetwork = true;
          RestrictAddressFamilies = [ "AF_UNIX" ];
          MemoryMax = "192M";
        };
      }
    );
    systemd.timers.mish-event-expiry = {
      partOf = [ target ];
      timerConfig = {
        OnCalendar = "@${toString cfg.expiresAt}";
        AccuracySec = "1s";
      };
    };
    systemd.services.mish-event-expiry = {
      description = "End the Mish event and release volatile storage";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${pkgs.systemd}/bin/systemctl --no-block stop ${target}";
      };
    };
  };
}
