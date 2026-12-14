{
  pkgs ? import <nixpkgs> { },
}:
assert pkgs.slskd.version == "0.26.2";
pkgs.slskd.overrideAttrs (old: {
  patches = (old.patches or [ ]) ++ [ ./hooks.patch ];
  postPatch = (old.postPatch or "") + ''
    cp ${./BridgeDecision.cs} src/slskd/BridgeDecision.cs
  '';
})
