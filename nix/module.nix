# Optional NixOS module, for running skydive-netem as a permanent service:
#
#   imports = [ skydive-netem.nixosModules.default ];
#   services.skydive-netem = { enable = true; openFirewall = true; };
self:
{ config, lib, pkgs, ... }:
let
  cfg = config.services.skydive-netem;
in
{
  options.services.skydive-netem = {
    enable = lib.mkEnableOption "the skydive-netem impairment API";
    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
    };
    listen = lib.mkOption { type = lib.types.str; default = "0.0.0.0"; };
    port = lib.mkOption { type = lib.types.port; default = 8777; };
    bridge = lib.mkOption { type = lib.types.str; default = "br0"; };
    uplink = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Bridge port towards the network. Null detects the default gateway's port.";
    };
    openFirewall = lib.mkOption { type = lib.types.bool; default = false; };
  };

  config = lib.mkIf cfg.enable {
    networking.firewall.allowedTCPPorts = lib.mkIf cfg.openFirewall [ cfg.port ];
    systemd.services.skydive-netem = {
      description = "skydive-netem impairment API";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      serviceConfig = {
        ExecStart = lib.escapeShellArgs ([
          "${cfg.package}/bin/skydive-netem" "serve"
          "--listen" cfg.listen "--port" (toString cfg.port) "--bridge" cfg.bridge
        ] ++ lib.optionals (cfg.uplink != null) [ "--uplink" cfg.uplink ]);
        RuntimeDirectory = "skydive-netem";
        StateDirectory = "skydive-netem";
        Restart = "on-failure";
        # The watchdog is forked into its own session; let it finish restoring.
        KillMode = "mixed";
      };
    };
  };
}
