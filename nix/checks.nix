{
  self,
  nixpkgs,
  system,
  pkgs,
}:
let
  nixos = nixpkgs.lib.nixosSystem {
    inherit system;
    modules = [
      self.nixosModules.default
      {
        system.stateVersion = "26.11";
        nixpkgs.overlays = [ self.overlays.default ];
        services.soulbridge = {
          enable = true;
          user = "alice";
          environmentFile = "/run/secrets/soulbridge.env";
          settings = {
            host = "nicotine";
            clients.reader = {
              key_env = "BRIDGE_READER_KEY";
              allow = [
                "search"
                "browse"
              ];
            };
          };
        };
      }
    ];
  };
  cfg = nixos.config;
  unit = cfg.systemd.user.units."soulbridge.service".text;
  profile = cfg.environment.etc."soulbridge/bridge.yml".source;
  package = self.packages.${system}.soulbridge;
in
{
  lint = pkgs.runCommand "soulbridge-lint" { nativeBuildInputs = [ pkgs.ruff ]; } ''
    cd ${self}
    ruff check --no-cache soulbridge tests
    ruff format --no-cache --check soulbridge tests
    touch "$out"
  '';

  service =
    assert cfg.services.soulbridge.package.outPath == package.outPath;
    assert pkgs.lib.hasInfix "ConditionUser=alice" unit;
    assert pkgs.lib.hasInfix "EnvironmentFile=/run/secrets/soulbridge.env" unit;
    assert
      cfg.systemd.user.services.soulbridge.serviceConfig.ExecStart
      == "${pkgs.lib.getExe package} -c ${profile} serve";
    pkgs.runCommand "soulbridge-service" { nativeBuildInputs = [ package ]; } ''
      export HOME="$TMPDIR/home"
      export BRIDGE_READER_KEY=temporary-check-reader
      mkdir -p "$HOME"
      soulbridge -c ${profile} serve &
      pid=$!
      trap 'kill "$pid" 2>/dev/null || true' EXIT
      for i in $(seq 1 100); do
        if test -S "$HOME/.local/state/soulbridge/control.sock"; then break; fi
        kill -0 "$pid"
        sleep 0.05
      done
      soulbridge -c ${profile} status | grep -F '"host": "nicotine"'
      kill -TERM "$pid"
      wait "$pid"
      trap - EXIT
      touch "$out"
    '';
}
