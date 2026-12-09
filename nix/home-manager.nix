{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.programs.engineer-drill;
  serverCfg = config.services.engineer-drill-server;
  toml = pkgs.formats.toml { };
  configFile = toml.generate "engineer-drill-config.toml" cfg.settings;
  engineerDrill = lib.getExe' cfg.package "engineer-drill";
  exportToken =
    tokenFile:
    lib.optionalString (tokenFile != null) ''
      ENGINEER_DRILL_API_TOKEN="$(< ${lib.escapeShellArg tokenFile})"
      export ENGINEER_DRILL_API_TOKEN
    '';
  remoteClient = pkgs.writeShellScriptBin "engineer-drill" ''
    ${exportToken cfg.server.tokenFile}
    exec ${engineerDrill} --server ${lib.escapeShellArg cfg.server.url} "$@"
  '';
  serverScript = pkgs.writeShellScript "engineer-drill-serve" ''
    ${exportToken serverCfg.tokenFile}
    exec ${engineerDrill} serve --host ${lib.escapeShellArg serverCfg.host} --port ${toString serverCfg.port}${lib.optionalString serverCfg.allowUnauthenticated " --allow-unauthenticated"}
  '';
  tokenFileOption =
    description:
    lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "/run/secrets/engineer_drill_api_token";
      inherit description;
    };
in
{
  options.programs.engineer-drill = {
    enable = lib.mkEnableOption "Engineer Drill engineering practice TUI";
    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ../package.nix { };
      defaultText = lib.literalExpression "pkgs.callPackage ../package.nix { }";
      description = "Engineer Drill package to install.";
    };
    settings = lib.mkOption {
      type = toml.type;
      default = { };
      description = ''
        Configuration written to engineer-drill/config.toml. Leave empty to manage
        that file yourself. Do not put credentials here: Nix store contents are public.
        The default agent command uses the existing Claude Code login.
      '';
      example = lib.literalExpression ''
        {
          study.topics = [ "concurrency" "c++" "rust" "low-level" "firmware" "architecture" ];
          study.project_probability = 0.5;
          projects = [
            {
              name = "my-project";
              path = "/home/me/src/my-project";
              features = [ "job scheduling" "memory ownership" ];
              exclude = [ "private/*" ];
            }
            {
              name = "work-project";
              repo = "git@github.example.com:team/project.git";
            }
          ];
        }
      '';
    };
    server = {
      url = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "http://studybox:8765";
        description = ''
          Point the `engineer-drill` command at a shared server instead of running
          locally. Questions, grading, and progress then come from that server.
        '';
      };
      tokenFile = tokenFileOption "File holding the server's bearer token, read at launch.";
    };
  };

  options.services.engineer-drill-server = {
    enable = lib.mkEnableOption "the Engineer Drill HTTP API as a systemd user service";
    host = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1";
      description = "Address to bind. Anything but loopback requires `tokenFile` or `allowUnauthenticated`.";
    };
    port = lib.mkOption {
      type = lib.types.port;
      default = 8765;
      description = "Port to listen on.";
    };
    tokenFile = tokenFileOption "File holding the bearer token clients must send, read at start.";
    allowUnauthenticated = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Serve beyond loopback without a token. Anyone who can reach the port can
        trigger agent calls and read history, so restrict it at the network level.
      '';
    };
  };

  config = lib.mkMerge [
    (lib.mkIf cfg.enable {
      home.packages = [
        cfg.package
      ]
      ++ lib.optional (cfg.server.url != null) (lib.hiPrio remoteClient);
    })

    (lib.mkIf (cfg.enable || serverCfg.enable) {
      xdg.configFile."engineer-drill/config.toml" = lib.mkIf (cfg.settings != { }) {
        source = configFile;
      };
    })

    (lib.mkIf serverCfg.enable {
      assertions = [
        {
          assertion = pkgs.stdenv.hostPlatform.isLinux;
          message = "services.engineer-drill-server uses systemd and is Linux-only.";
        }
        {
          assertion =
            lib.elem serverCfg.host [
              "127.0.0.1"
              "::1"
              "localhost"
            ]
            || serverCfg.tokenFile != null
            || serverCfg.allowUnauthenticated;
          message = "services.engineer-drill-server needs tokenFile or allowUnauthenticated when binding beyond loopback.";
        }
      ];

      systemd.user.services.engineer-drill-server = {
        Unit.Description = "Engineer Drill HTTP API";
        # Restart on config changes; the server reads config.toml only at startup.
        Unit.X-Restart-Triggers = lib.optional (cfg.settings != { }) configFile;
        Service = {
          ExecStart = "${serverScript}";
          # The agent command (e.g. claude) is resolved from the user's profile.
          Environment = [ "PATH=${config.home.profileDirectory}/bin:/run/current-system/sw/bin" ];
          Restart = "on-failure";
          RestartSec = 5;
        };
        Install.WantedBy = [ "default.target" ];
      };
    })
  ];
}
