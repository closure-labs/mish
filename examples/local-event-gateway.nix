# Import alongside the Mish NixOS module. Set the site address, operating
# window, credentials, peer identity and qualified radio parameters per site.
{ lib, ... }:
{
  networking.interfaces.eth1.ipv4.addresses = [
    {
      address = "10.34.1.1";
      prefixLength = 24;
    }
  ];

  services.mish.relay = {
    enable = true;
    eventId = "winter-2026";
    startsAt = 1796641200; # Set this to the scheduled UTC start in Unix seconds.
    interface = "eth1";
    address = "10.34.1.1";
    hostName = "site-a.event.example.org";
    tls.certificateFile = "/run/mish-credentials/event-chain.pem";
    tls.keyFile = "/run/mish-credentials/event-key.pem";

    # Set webRoot = null if this event uses native clients only.

    backhaul = {
      # Enable after setting the identity, device and radio profile for this site.
      identityFile = "/var/lib/mish-credentials/rns-identity";
      peerIdentity = "11111111111111111111111111111111";
      rnode = {
        device = "/dev/serial/by-id/REPLACE-WITH-RNODE";
        frequency = 915000000;
        txPower = 10;
        shortAirtimePercent = 33;
        longAirtimePercent = 1.5;
      };
    };
  };

  nixpkgs.config.allowUnfreePredicate = pkg: lib.getName pkg == "rns";
}
