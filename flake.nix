{
  description = "Engineer Drill: project-aware engineering flashcards in your terminal";

  inputs.nixpkgs.url = "github:nixos/nixpkgs?ref=nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "aarch64-darwin"
        "x86_64-darwin"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in
    {
      homeManagerModules.default = import ./nix/home-manager.nix;
      overlays.default = final: _: {
        engineer-drill = final.callPackage ./package.nix { };
      };
      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          package = pkgs.callPackage ./package.nix { };
        in
        {
          default = package;
          engineer-drill = package;
        }
      );
      apps = forAllSystems (system: {
        server = {
          type = "app";
          program = "${self.packages.${system}.default}/bin/engineer-drill-server";
        };
        default = {
          type = "app";
          program = "${self.packages.${system}.default}/bin/engineer-drill";
        };
      });
      checks = forAllSystems (system: {
        engineer-drill = self.packages.${system}.default;
      });
      formatter = forAllSystems (system: nixpkgs.legacyPackages.${system}.nixfmt);
      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.mkShell {
            packages = [
              (pkgs.python3.withPackages (ps: [
                ps.textual
                ps.setuptools
              ]))
              pkgs.git
              pkgs.ruff
            ];
            shellHook = ''
              export PYTHONPATH="$PWD/src''${PYTHONPATH:+:$PYTHONPATH}"
            '';
          };
        }
      );
    };
}
