{ pkgs }:
let
  source = repo: revision: sha256: builtins.fetchTarball {
    url = "https://codeload.github.com/${repo}/tar.gz/${revision}";
    inherit sha256;
  };
  reply = source "Nachtalb/auto_reply" "1c8985e55a32a1986d52e647b50b7a43c9044c1c" "02hvbcan5ii8ljkvfzamvp88qam9qykp1fl57c4sjbz0r6g82z11";
  core = source "Nachtalb/np_plugin.core" "504c235f8e34f66c50e6372ae1614faaf40ed6ff" "0bdcbbrjmwxslwvsm30y95049lqva02zlhyh06h6km51bkwkgyzh";
in {
  AUTO_REPLY = pkgs.runCommand "auto_reply" { } ''
    mkdir -p $out/auto_reply/core
    cp -r ${reply}/. $out/
    chmod u+w $out/auto_reply/core
    cp -r ${core}/. $out/auto_reply/core/
  '';
  UPLOAD_PLAYLIST = source "flankstaek/upload-playlist" "4c789e39088f77ae0bcf5d0948eaa0c6ac903bd6" "1w3dmk49pnd4s8g6j62qm09vsvl8gncn7glfcq7i4xwagpfq5mgw";
  SOULARR = source "mrusse/soularr" "33116daedb54f692e9209cb580b952f07a10cd4c" "1a2ci6d8rqix6hy2mda3swd6hms5ihy8gq98clxfv50fb9bl6ans";
  SLSKD_API = source "bigoulours/slskd-python-api" "v0.1.5" "04lb5prln3drhy4j0a7s1wf6pbwhw5bcazcaiirm3ndxrivxnb1b";
}
