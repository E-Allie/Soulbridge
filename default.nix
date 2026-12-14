{ pkgs ? import <nixpkgs> { } }:
assert pkgs.nicotine-plus.version == "3.3.11";
pkgs.python3Packages.buildPythonApplication {
  pname = "soulbridge";
  version = "0.1.0";
  pyproject = true;
  src = pkgs.lib.fileset.toSource {
    root = ./.;
    fileset = pkgs.lib.fileset.unions [ ./soulbridge ./pyproject.toml ];
  };
  build-system = [ pkgs.python3Packages.setuptools ];
  dependencies = with pkgs.python3Packages; [ aiohttp pyyaml ];
  makeWrapperArgs = [
    "--prefix" "PATH" ":" "${pkgs.lib.makeBinPath [ pkgs.bubblewrap ]}"
    "--set-default" "NICOTINE_SITE" "${pkgs.nicotine-plus}/${pkgs.python3.sitePackages}"
  ];
  pythonImportsCheck = [ "soulbridge.cli" ];
}
