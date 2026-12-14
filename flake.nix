{
  description = "Soulbridge: Nicotine+ plugins on slskd and slskd integrations on Nicotine+";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      forLinux = nixpkgs.lib.genAttrs [
        "x86_64-linux"
        "aarch64-linux"
      ];
    in
    {
      overlays.default = final: _prev: {
        soulbridge = import ./. { pkgs = final; };
        slskd-soulbridge = import ./daemon { pkgs = final; };
      };

      packages = forLinux (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system}.extend self.overlays.default;
        in
        {
          inherit (pkgs) soulbridge slskd-soulbridge;
          default = pkgs.soulbridge;
        }
      );

      devShells = forLinux (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = import ./shell.nix { inherit pkgs; };
          integration = import ./shell.nix {
            inherit pkgs;
            integration = true;
            patched = true;
          };
        }
      );

      nixosModules.default = import ./nix/service.nix { inherit self; };

      checks = forLinux (
        system:
        import ./nix/checks.nix {
          inherit self nixpkgs system;
          pkgs = nixpkgs.legacyPackages.${system};
        }
      );

      formatter = forLinux (system: nixpkgs.legacyPackages.${system}.nixfmt);
    };
}
