# Soulbridge

Soulbridge runs Nicotine+ plugins against slskd and exposes a subset of slskd’s API and events to programs using Nicotine+. The host client handles the Soulseek connection, shares and transfers.

- [slskd as host](#slskd-as-host) runs Python plugins such as Upload Playlist and Auto Reply in separate processes.
- [Nicotine+ as host](#nicotine-as-host) runs slskd scripts and webhooks and accepts API requests from clients such as Soularr.

## Build and install on Linux

Choose the [Python installation](#python-and-pip) or the [Nix build](#nix-and-nixos). Both use the same `soulbridge` commands below. Run them from the repository root as your regular user.

Both modes require **Nicotine+ 3.3.11** for its plugin and event APIs. With slskd as host, only the Python runtime from Nicotine+ is needed. With Nicotine+ as host, run the [desktop or headless client](https://nicotine-plus.org/doc/DOWNLOADS.html) and install the bridge plugin into its profile. The slskd compatibility target is [0.26.2](https://github.com/slskd/slskd/releases/tag/0.26.2).

### Python and pip

Install Python 3.11 or newer with `venv`, pip and SQLite support. Sandboxed plugins and scripts also need Bubblewrap (`bwrap`) and permission to create Linux user namespaces. The examples use Git, curl and OpenSSL. Both host modes were tested on Debian 12 with Python 3.11.

| Distribution | Packages |
|---|---|
| Debian / Ubuntu | `sudo apt install python3 python3-venv python3-pip bubblewrap git curl openssl` |
| Fedora | `sudo dnf install python3 python3-pip bubblewrap git curl openssl` |
| Arch Linux | `sudo pacman -S --needed python python-pip bubblewrap git curl openssl` |

On other distributions, use the equivalent packages. Check `python3 --version` first. If the default Python is older than 3.11, select a newer interpreter for the `venv` command.

```sh
git clone https://github.com/E-Allie/Soulbridge.git
cd Soulbridge
```

From an existing checkout, start here. Pip builds the project from `pyproject.toml`, installs `aiohttp` and `PyYAML`, and creates the CLI.

```sh
export NICOTINE_SITE="$HOME/.local/share/soulbridge-runtime"
python3 -m venv "$NICOTINE_SITE/venv"
. "$NICOTINE_SITE/venv/bin/activate"
python -m pip install .
soulbridge --help
```

**For slskd as host**, install the [pinned Nicotine+ package](https://pypi.org/project/nicotine-plus/3.3.11/) into the runtime directory. This step also supplies the runtime for the local tests. You can skip it when using only the Nicotine+ host plugin.

```sh
python -m pip install --no-deps --target "$NICOTINE_SITE" 'nicotine-plus==3.3.11'
soulbridge inspect "$NICOTINE_SITE/pynicotine/plugins/anti_shout"
```

Keep `pynicotine/` and `venv/` together under `NICOTINE_SITE`. The worker sandbox mounts that directory read-only and needs both the plugin code and `venv/bin/python`. Keep secrets and writable state elsewhere.

In each new terminal, return to the checkout and activate the same environment.

```sh
export NICOTINE_SITE="$HOME/.local/share/soulbridge-runtime"
. "$NICOTINE_SITE/venv/bin/activate"
```

After a source update, rerun `python -m pip install .` and restart the service. To build a wheel for another machine, run `python -m pip wheel --no-deps --wheel-dir dist .`. Install the resulting wheel in place of `.` on that machine and repeat the runtime setup for the chosen host.

### Nix and NixOS

The flake supports x86-64 and ARM64 Linux. Enable `nix-command` and `flakes` in Nix. The package supplies Python, Bubblewrap and the pinned Nicotine+ runtime.

From the checkout, use `nix shell .` in each terminal for the `soulbridge` commands below. For a single command, use `nix run`. To keep a local build, use `nix build`.

```sh
nix run . -- --help
nix build .#soulbridge
./result/bin/soulbridge --help
nix shell .
```

Without a checkout, use `nix shell github:E-Allie/Soulbridge`. For source development and tests, see [Development](#development).

### NixOS overlay

Add the input to your system flake and include `soulbridge` in its `outputs` arguments. This example adds the CLI to an existing host. Keep your own host name and system modules.

```nix
{
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  inputs.soulbridge.url = "github:E-Allie/Soulbridge";

  outputs = { nixpkgs, soulbridge, ... }: {
    nixosConfigurations.myhost = nixpkgs.lib.nixosSystem {
      modules = [
        ./configuration.nix
        ({ pkgs, ... }: {
          nixpkgs.overlays = [ soulbridge.overlays.default ];
          environment.systemPackages = [ pkgs.soulbridge ];
        })
      ];
    };
  };
}
```

The overlay uses the host’s Nixpkgs. It adds `pkgs.soulbridge` (requires Nicotine+ 3.3.11) and `pkgs.slskd-soulbridge` (requires slskd 0.26.2). The regular `pkgs.slskd` stays available. To opt into the [patched daemon](#optional-daemon-patch) on an existing slskd service, set `services.slskd.package = pkgs.slskd-soulbridge;`.

If your Nixpkgs has different client versions, omit the overlay and install `soulbridge.packages.${pkgs.stdenv.hostPlatform.system}.default` directly. This uses the flake’s locked dependencies.

### NixOS user service

To manage the service declaratively, add the following entries to the host’s `modules` list. The module installs the CLI and works with or without the overlay. It starts a systemd user unit for the specified account at login. Use the same account as Nicotine+ so both processes can access the private socket.

```nix
soulbridge.nixosModules.default
{
  services.soulbridge = {
    enable = true;
    user = "alice";
    environmentFile = "/run/secrets/soulbridge.env";
    settings = {
      host = "nicotine";
      port = 5035;
      clients.reader = {
        key_env = "BRIDGE_READER_KEY";
        allow = [ "search" "browse" ];
      };
    };
  };
}
```

Set `user` to an existing login and create the environment file with a line such as `BRIDGE_READER_KEY=your-random-key`. Only the service user needs read access. **Keep secrets out of `settings`** because the generated YAML is public in the Nix store. For a private YAML file, replace `settings` with `configFile = "/run/secrets/soulbridge.yml";`. Both file options take quoted absolute paths. With neither profile option set, the service reads `~/.config/soulbridge/bridge.yml`.

For the example above, install and enable the [Nicotine+ plugin](#nicotine-as-host) once. The module manages the service and profile, so skip the manual YAML copy and foreground startup. For [slskd](#slskd-as-host), set `settings.host = "slskd";` and supply `username`, `url`, `webhook_env` and `plugins` under `settings`. Put the matching webhook key in `environmentFile` and configure the daemon’s webhook separately.

After applying the system configuration, check the unit and generated profile as the selected user.

```sh
systemctl --user status soulbridge.service
soulbridge -c /etc/soulbridge/bridge.yml status
```

## Running the service

Choose [slskd](#slskd-as-host) or [Nicotine+](#nicotine-as-host) for each profile. The commands below read `./bridge.yml` and run in the foreground. Stop the service with Ctrl+C. To select a different file, put `-c` before the command, for example `soulbridge -c ~/.config/soulbridge/bridge.yml status`. See [systemd user service](#systemd-user-service) for automatic startup.

Each profile needs its own port and state directory. Defaults are `127.0.0.1:5035` and `$XDG_STATE_HOME/soulbridge` (usually `~/.local/state/soulbridge`). The service user must own `state_dir` with permissions `0700`. Keep keys outside the checkout and use a different key for each role. Stop the service before backing up its state.

## slskd as host

Start with [slskd-host.yml](examples/slskd-host.yml). The example enables Anti-Shout and Spamfilter. For a new profile, generate the webhook key once and save it in a private file.

```sh
umask 077
cp -i examples/slskd-host.yml bridge.yml
mkdir -p "$HOME/.config/soulbridge"
test -s "$HOME/.config/soulbridge/webhook.key" || openssl rand -hex 32 > "$HOME/.config/soulbridge/webhook.key"
```

1. In `bridge.yml`, set `username` to your Soulseek login and `url` to the daemon URL, including any base path.
2. Copy the value in `webhook.key` into the `X-Soulbridge-Key` header in the [slskd webhook](examples/slskd-webhook.yml).
3. Merge the webhook into `slskd.yml`, keeping only the events your plugins need. Start Soulbridge with the saved key and reload the daemon configuration.

```sh
export BRIDGE_WEBHOOK_KEY="$(cat "$HOME/.config/soulbridge/webhook.key")"
soulbridge serve
```

In another terminal, run `soulbridge status` with the same profile. Check that both workers report `"running": true`. The output includes commands, loaded hooks, delivery counts, errors and recent chat text.

For REST calls and connection state, set `key_env: BRIDGE_API_KEY` and supply an slskd API key with the permissions those calls require. Two optional settings control updates.

- `poll_seconds: 10` checks recent event history for missed deliveries. The first poll establishes a starting point. Chat recovery is disabled by default.
- `signalr: true` subscribes to the application and search hubs.

If the services are in separate containers, use a private network, set `bind` explicitly and replace loopback URLs with the corresponding service names. Use TLS outside a trusted local network.

### Plugins

The YAML key is the plugin ID. For bundled plugins, omit `path`. For external plugins, point it at the directory containing `PLUGININFO` and `__init__.py`.

```yaml
plugins:
  upload_playlist:
    enabled: true
    path: /srv/plugins/upload_playlist
    path_map:
      /shares/music: /srv/music
    settings: {dedup: true}
  auto_reply:
    enabled: true
    path: /srv/plugins/auto_reply
    allow: [send]
    settings:
      check_update: false
      private_replies: "ping=pong {sender}"
```

Inspect a plugin before enabling it. The scanner reads the source without importing it and can miss dynamic dependencies.

```sh
soulbridge inspect /srv/plugins/upload_playlist
soulbridge command /playlist-path
soulbridge reload upload_playlist
soulbridge disable upload_playlist
```

Settings persist per worker. YAML values take precedence at startup. Restart the service to reread YAML. Reload and disable apply to the current session. When commands conflict, the first plugin loaded for that interface wins. Incoming chat never invokes CLI commands. The `send` command sends a live message.

**Files.** Map each daemon root to one local directory. Soulseek virtual paths retain their backslashes. To let a worker open media files, add `read_only: [/srv/music]`. Upload Playlist writes its M3U8 and SQLite history under `state_dir/plugins/upload_playlist/`. The player must be able to resolve the mapped paths. The worker starts without desktop upload history.

**Permissions.** Workers use the Nicotine+ command dispatcher and scheduler. Bubblewrap isolates their network and writable state. Grant individual operations through `allow` using `send`, `search`, `browse` and `download`. Only use `sandbox: false` for trusted code. It grants the plugin the service user’s access.

**Compatibility.** GTK widgets, native transfer queues, user statistics and non-global searches are unsupported. The optional `ignored` list matches usernames only. Use `allow_partial: true` to try a plugin with unsupported dependencies. On stock slskd, chat filters affect the bridge’s view and subsequent plugins. MultiPaste can split bridge sends with the `send` permission. Filtering daemon history and other clients requires the [daemon patch](#optional-daemon-patch).

## Nicotine+ as host

Start with [nicotine-host.yml](examples/nicotine-host.yml) as the user who runs Nicotine+. The example grants the reader key permission to search and browse. For scripts and webhooks only, remove `clients` from the YAML and skip the key setup.

```sh
umask 077
cp -i examples/nicotine-host.yml bridge.yml
mkdir -p "$HOME/.config/soulbridge"
test -s "$HOME/.config/soulbridge/reader.key" || openssl rand -hex 32 > "$HOME/.config/soulbridge/reader.key"
soulbridge install
```

The installer copies the native plugin to `~/.local/share/nicotine/plugins/soulbridge_host` and refuses to overwrite an installation. For a custom profile, use `soulbridge install /path/to/plugins` instead. Enable **Soulbridge** in Nicotine+ plugin preferences. If you changed `state_dir`, set the socket preference to the absolute path of `host.sock` in that directory. Both processes must be able to access the same socket.

```sh
export BRIDGE_READER_KEY="$(cat "$HOME/.config/soulbridge/reader.key")"
soulbridge serve
```

In another terminal, `soulbridge status` should show `"connected": true` once the plugin connects. The application API reports the separate Soulseek login state.

### Scripts and webhooks

```sh
soulbridge import /path/to/slskd.yml
```

This prints the integration definitions with all targets disabled. The output can include private headers. Merge selected targets into `bridge.yml` and set `enabled: true` individually. Before enabling the example script on a non-Nix system, replace `/run/current-system/sw/bin/bash` with the absolute path from `command -v bash` and put `postprocess.sh` in the scripts directory.

Set `on` to a list of event names or `[Any]`. Both delivery methods receive the same JSON, including the event ID, UTC timestamp and version. Supported events cover completed uploads and downloads, completed download directories, incoming private and room messages, and server connections and disconnections. Directory completion is inferred from observed files and pending siblings.

- Scripts read JSON from `SLSKD_SCRIPT_DATA`. Use an absolute `run.executable` and an `arglist` of strings. Convert imported `args` to an argument list. The sandbox mounts `scripts_dir` (default `state_dir/scripts`) read-only. Write output to `$HOME`, which maps to `state_dir/script-data/NAME`. Shell `command` mode requires `trusted_shell: true` and `sandbox: false`. Never interpolate peer data into shell commands.
- Webhooks receive an HTTP POST. Configure `call.headers`, `timeout` in milliseconds and `retry.attempts` as needed. The service verifies TLS certificates and refuses redirects. Receivers should deduplicate deliveries by event ID.

### API clients and Soularr

Set the slskd host to the service URL and supply `X-API-Key`. For the default URL, list routes with the reader key from the example.

```sh
export BRIDGE_READER_KEY="$(cat "$HOME/.config/soulbridge/reader.key")"
curl -fsS -H "X-API-Key: $BRIDGE_READER_KEY" \
  http://127.0.0.1:5035/api/v0/bridge/capabilities
```

A configured `url_base` precedes `/api/v0`. The compatibility version is 0.26.2. Routes cover application state, global searches, public directory lookups, grouped downloads, batches, cancellation, scoped cleanup and sending private or joined-room messages. Administration, JWT sign-in and remote file management are unavailable.

For Soularr, give a dedicated consumer `[search, browse, download]` and set `downloads` to an absolute path. Soularr and Lidarr must see the same files at their respective configured paths. Non-batch downloads use the remote folder basename. Duplicate requests and existing destinations are rejected. Keep the consumer name stable across restarts. Cleanup hides only that consumer’s completed records and leaves files and desktop transfers alone.

Searches can add desktop tabs and history entries. Directory lookups use a bounded public-share browse. Large responses can exceed the limit. A desktop crash can lose events before handoff. The service flags uncertain deliveries and avoids repeating unconfirmed writes.

## systemd user service

Skip this section if using the [NixOS module](#nixos-user-service). For manual setup, stop the foreground service and copy your working profile and the [example unit](examples/soulbridge.service).

```sh
umask 077
mkdir -p ~/.config/soulbridge ~/.config/systemd/user
cp -i bridge.yml ~/.config/soulbridge/bridge.yml
cp -i examples/soulbridge.service ~/.config/systemd/user/soulbridge.service
```

Create `~/.config/soulbridge/environment` with permissions `0600`. Put the keys referenced by your YAML there, one `NAME=value` per line without `export`. Use the values you tested in the foreground. The unit does not inherit your shell’s virtual environment.

For the pip installation, replace the `ExecStart` line in the copied unit with these two lines under `[Service]`.

```ini
Environment=NICOTINE_SITE=%h/.local/share/soulbridge-runtime
ExecStart=%h/.local/share/soulbridge-runtime/venv/bin/soulbridge -c %h/.config/soulbridge/bridge.yml serve
```

For a local Nix build, use the absolute path to `result/bin/soulbridge` in `ExecStart` and keep the build symlink. The Nix wrapper supplies `NICOTINE_SITE`.

```sh
systemctl --user daemon-reload
systemctl --user enable --now soulbridge.service
systemctl --user status soulbridge.service
```

## Optional daemon patch

The [source overlay](daemon/) filters incoming room and private messages before storage and push notifications. It also intercepts outgoing chat and global search text. Skip this section for stock slskd or a Nicotine+ host.

**With Nix**, build from the Soulbridge checkout.

```sh
nix build .#slskd-soulbridge -o result-hooks
```

**Without Nix**, install Bash, Git, the [.NET 10 SDK](https://dotnet.microsoft.com/en-us/download/dotnet/10.0) and Node.js with npm (tested with Node.js 24). Start in the Soulbridge checkout. The [upstream build scripts](https://github.com/slskd/slskd/tree/0.26.2/bin) build the web UI and server in a fresh sibling directory.

This example targets x86-64 Linux with glibc. For another target, replace `linux-x64` with the appropriate [.NET runtime identifier](https://learn.microsoft.com/en-us/dotnet/core/rid-catalog), such as `linux-arm64` for ARM64 with glibc.

```sh
(
  set -e
  git clone --depth 1 --branch 0.26.2 https://github.com/slskd/slskd.git ../slskd-0.26.2
  git -C ../slskd-0.26.2 apply "$PWD/daemon/hooks.patch"
  cp daemon/BridgeDecision.cs ../slskd-0.26.2/src/slskd/
  cd ../slskd-0.26.2
  ./bin/build --skip-tests --version 0.26.2
  ./bin/publish --no-prebuild --version 0.26.2 --runtime linux-x64
)
```

The executable is `./result-hooks/bin/slskd` for Nix or `../slskd-0.26.2/dist/linux-x64/slskd` for the example above. Keep the published directory together, including `wwwroot` and `config`. The self-contained binary still needs the [native .NET runtime libraries](https://learn.microsoft.com/en-us/dotnet/core/install/linux), including ICU (`libicu72` on Debian 12).

Set `SOULBRIDGE_URL=http://127.0.0.1:5035/decision` and a fresh `SOULBRIDGE_KEY` in the daemon environment. Give the bridge the same key and set `decision_env: SOULBRIDGE_KEY` in its profile. Run the patched daemon in place of the stock binary. MultiPaste also needs the bridge REST key and `send` permission.

The daemon waits up to 100 ms for a decision. With `SOULBRIDGE_REQUIRED=1`, a failed decision withholds chat or rejects the search. Otherwise the original action proceeds. The bridge releases child sends only after the daemon accepts the decision.

To roll back, stop the patched daemon, remove the decision settings on both sides and restart the stock binary. This overlay is for local use. See the upstream [license](https://github.com/slskd/slskd/blob/0.26.2/LICENSE) and [fork guide](https://github.com/slskd/slskd/blob/0.26.2/FORKING.md) before distribution.

## Development

**With pip**, activate the environment and install the pinned runtime as above. Run the local tests from the checkout. Tests that need unavailable external programs or plugin sources report skips with reasons.

```sh
python -m pip install pytest pytest-asyncio
python -m pytest -q -rs
```

If a worker exits immediately, check `bwrap --version`, `python -m pip check` and `soulbridge inspect "$NICOTINE_SITE/pynicotine/plugins/anti_shout"`. A namespace permission error means the host or container policy prevents Bubblewrap from starting. Run the service on a Linux host that permits user namespaces.

**With Nix**, run `nix develop` in the checkout. Its `soulbridge` command runs `python -m soulbridge` from the working tree, so edits take effect on the next invocation. For one-off checks, run the following from the checkout.

```sh
nix flake check
nix develop --command python -m pytest -q -rs
nix develop .#integration --command python -m pytest -q -rs
```

`nix flake check` checks formatting and lint, evaluates the NixOS unit and starts the packaged service with a generated profile. The default development shell runs the local tests. The integration shell adds [pinned plugins and clients](tests/sources.nix) and the patched daemon. Tests use loopback HTTP, temporary profiles, synthetic peers and a simulated Lidarr. No live Soulseek credentials are needed.
