{ self }:
{
  config,
  lib,
  pkgs,
  utils,
  ...
}:
let
  cfg = config.services.soulbridge;
  format = pkgs.formats.yaml { };
  # Runtime paths must stay strings. Interpolating a Nix path could copy its contents to the store.
  runtimePath = lib.types.addCheck lib.types.externalPath builtins.isString;
  generated = cfg.settings != null;
  yaml = format.generate "soulbridge.yml" cfg.settings;
  configArg =
    if generated then
      toString yaml
    else if cfg.configFile != null then
      utils.escapeSystemdExecArg cfg.configFile
    else
      "%h/.config/soulbridge/bridge.yml";
in
{
  options.services.soulbridge = {
    enable = lib.mkEnableOption "Soulbridge as a systemd user service";

    user = lib.mkOption {
      type = lib.types.strMatching "[a-zA-Z_][a-zA-Z0-9_.-]*";
      example = "alice";
      description = "Existing login account that runs the service. Use the Nicotine+ account for a desktop host.";
    };

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.soulbridge or self.packages.${pkgs.stdenv.hostPlatform.system}.soulbridge;
      defaultText = "The overlay package when available, otherwise the flake's pinned package.";
      description = "Soulbridge package to install and run.";
    };

    settings = lib.mkOption {
      type = lib.types.nullOr (
        lib.types.submodule {
          freeformType = format.type;
          options = {
            host = lib.mkOption {
              type = lib.types.enum [
                "nicotine"
                "slskd"
              ];
              description = "Client that owns the Soulseek connection.";
            };
            bind = lib.mkOption {
              type = lib.types.str;
              default = "127.0.0.1";
              description = "Address for the HTTP listener.";
            };
            port = lib.mkOption {
              type = lib.types.port;
              default = 5035;
              description = "Port for the HTTP listener.";
            };
          };
        }
      );
      default = null;
      example = lib.literalExpression ''
        {
          host = "nicotine";
          clients.reader = {
            key_env = "BRIDGE_READER_KEY";
            allow = [ "search" "browse" ];
          };
        }
      '';
      description = ''
        YAML profile generated at /etc/soulbridge/bridge.yml. All settings are
        public in the Nix store. Put key names here and their values in
        environmentFile. Use configFile for a profile containing secrets.
      '';
    };

    configFile = lib.mkOption {
      type = lib.types.nullOr runtimePath;
      default = null;
      example = "/run/secrets/soulbridge.yml";
      description = ''
        Absolute path to a private runtime profile, mutually exclusive with settings.
        With neither option set, the service reads %h/.config/soulbridge/bridge.yml.
      '';
    };

    environmentFile = lib.mkOption {
      type = lib.types.nullOr runtimePath;
      default = null;
      example = "/run/secrets/soulbridge.env";
      description = "Absolute path to a user-readable systemd environment file containing NAME=value lines.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = !generated || cfg.configFile == null;
        message = "Set only one of services.soulbridge.settings and services.soulbridge.configFile.";
      }
      {
        assertion =
          !generated
          || cfg.settings.host != "slskd"
          || lib.all (key: builtins.isString (cfg.settings.${key} or null) && cfg.settings.${key} != "") [
            "username"
            "url"
            "webhook_env"
          ];
        message = "Soulbridge's slskd host requires username, url and webhook_env in services.soulbridge.settings.";
      }
    ];

    environment.systemPackages = [ cfg.package ];
    environment.etc."soulbridge/bridge.yml" = lib.mkIf generated { source = yaml; };

    systemd.user.services.soulbridge = {
      description = "Soulbridge plugin service";
      wantedBy = [ "default.target" ];
      unitConfig.ConditionUser = cfg.user;
      serviceConfig = {
        ExecStart = "${lib.getExe cfg.package} -c ${configArg} serve";
        EnvironmentFile = lib.mkIf (cfg.environmentFile != null) cfg.environmentFile;
        Restart = "on-failure";
        RestartSec = "5s";
        UMask = "0077";
      };
    };
  };
}
