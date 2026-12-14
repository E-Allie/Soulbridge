{
  pkgs ? import <nixpkgs> { },
  integration ? false,
  patched ? false,
}:
let
  python = pkgs.python3.withPackages (
    p: with p; [
      aiohttp
      pyyaml
      pytest
      pytest-asyncio
      requests
      pyarr
      music-tag
    ]
  );
in
pkgs.mkShellNoCC (
  {
    packages = [
      python
      (pkgs.writeShellScriptBin "soulbridge" ''
        exec ${python}/bin/python -m soulbridge "$@"
      '')
      pkgs.bubblewrap
      pkgs.slskd
      pkgs.ruff
    ];
    NICOTINE_SITE = "${pkgs.nicotine-plus}/${pkgs.python3.sitePackages}";
    PYTHONDONTWRITEBYTECODE = "1";
  }
  // pkgs.lib.optionalAttrs integration (import ./tests/sources.nix { inherit pkgs; })
  // pkgs.lib.optionalAttrs patched {
    PATCHED_SLSKD = "${import ./daemon { inherit pkgs; }}/bin/slskd";
  }
)
