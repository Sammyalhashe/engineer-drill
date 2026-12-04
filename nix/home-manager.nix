{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.programs.engineer-drill;
  toml = pkgs.formats.toml { };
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
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ cfg.package ];
    xdg.configFile."engineer-drill/config.toml" = lib.mkIf (cfg.settings != { }) {
      source = toml.generate "engineer-drill-config.toml" cfg.settings;
    };
  };
}
