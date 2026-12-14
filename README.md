# Soulbridge

Soulbridge runs Nicotine+ plugins against slskd and exposes a subset of slskd’s API and events to programs using Nicotine+. The host client handles the Soulseek connection, shares and transfers.

- [slskd as host](#slskd-as-host) runs Python plugins such as Upload Playlist and Auto Reply in separate processes.
- [Nicotine+ as host](#nicotine-as-host) runs slskd scripts and webhooks and accepts API requests from clients such as Soularr.

## Build on NixOS

Tested with Nicotine+ 3.3.11, slskd 0.26.2 and Python 3.14. The Nix expressions use `<nixpkgs>`. Both modes depend on Nicotine+ 3.3.11 for its plugin and event APIs.

```sh
nix-build
./result/bin/soulbridge --help
```

The CLI reads `./bridge.yml` by default. To select a different file, put `-c` before the command.

```sh
./result/bin/soulbridge -c ~/.config/soulbridge/bridge.yml serve
```

Each profile needs its own port and state directory. Defaults are `127.0.0.1:5035` and `$XDG_STATE_HOME/soulbridge` (usually `~/.local/state/soulbridge`). The service user must own `state_dir` with permissions `0700`. Stop the service before backing it up.

The [systemd user unit](examples/soulbridge.service) assumes a Nix profile installation. For a local build, set `ExecStart` to the absolute path of the executable. Keep configuration files private and use a different random key for each role.

## slskd as host

Start with [slskd-host.yml](examples/slskd-host.yml). The example enables Anti-Shout and Spamfilter.

1. Copy the example to `bridge.yml`. Set `username` to your Soulseek login and `url` to the daemon URL, including any base path.
2. Generate a secret with `openssl rand -hex 32`. Set `BRIDGE_WEBHOOK_KEY` in the service environment and use the same secret for `X-Soulbridge-Key` in the [slskd webhook](examples/slskd-webhook.yml).
3. Merge the webhook into `slskd.yml`, keeping only the events your plugins need. Start Soulbridge and reload the daemon configuration.

```sh
./result/bin/soulbridge serve
```

In another terminal, run `./result/bin/soulbridge status` with the same profile. The output includes commands, loaded hooks, delivery counts, errors and recent chat text.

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
./result/bin/soulbridge inspect /srv/plugins/upload_playlist
./result/bin/soulbridge command /playlist-path
./result/bin/soulbridge reload upload_playlist
./result/bin/soulbridge disable upload_playlist
```

Settings persist per worker. YAML values take precedence at startup. Restart the service to reread YAML. Reload and disable apply to the current session. When commands conflict, the first plugin loaded for that interface wins. Incoming chat never invokes CLI commands. The `send` command sends a live message.

**Files.** Map each daemon root to one local directory. Soulseek virtual paths retain their backslashes. To let a worker open media files, add `read_only: [/srv/music]`. Upload Playlist writes its M3U8 and SQLite history under `state_dir/plugins/upload_playlist/`. The player must be able to resolve the mapped paths. The worker starts without desktop upload history.

**Permissions.** Workers use the Nicotine+ command dispatcher and scheduler. Bubblewrap isolates their network and writable state. Grant individual operations through `allow` using `send`, `search`, `browse` and `download`. Only use `sandbox: false` for trusted code. It grants the plugin the service user’s access.

**Compatibility.** GTK widgets, native transfer queues, user statistics and non-global searches are unsupported. The optional `ignored` list matches usernames only. Use `allow_partial: true` to try a plugin with unsupported dependencies. On stock slskd, chat filters affect the bridge’s view and subsequent plugins. MultiPaste can split bridge sends with the `send` permission. Filtering daemon history and other clients requires the [daemon patch](#optional-daemon-patch).

## Nicotine+ as host

1. Copy [nicotine-host.yml](examples/nicotine-host.yml) to `bridge.yml`. Set `BRIDGE_READER_KEY` or omit `clients` for scripts and webhooks only.
2. Run `./result/bin/soulbridge install` as your desktop user. For a custom profile, pass its plugins directory as the argument. The installer leaves existing installations untouched.
3. Enable Soulbridge in Nicotine+ plugin preferences. If you changed `state_dir`, set the socket preference to the absolute path of `host.sock` in that directory.
4. Start `./result/bin/soulbridge serve` as the same user. In a second terminal, `./result/bin/soulbridge status` should show `"connected": true` once the plugin connects. The application API reports the separate Soulseek login state.

### Scripts and webhooks

```sh
./result/bin/soulbridge import /path/to/slskd.yml
```

This prints the integration definitions with all targets disabled. The output can include private headers. Merge selected targets into `bridge.yml` and set `enabled: true` individually.

Set `on` to a list of event names or `[Any]`. Both delivery methods receive the same JSON, including the event ID, UTC timestamp and version. Supported events cover completed uploads and downloads, completed download directories, incoming private and room messages, and server connections and disconnections. Directory completion is inferred from observed files and pending siblings.

- Scripts read JSON from `SLSKD_SCRIPT_DATA`. Use an absolute `run.executable` and an `arglist` of strings. Convert imported `args` to an argument list. The sandbox mounts `scripts_dir` (default `state_dir/scripts`) read-only. Write output to `$HOME`, which maps to `state_dir/script-data/NAME`. Shell `command` mode requires `trusted_shell: true` and `sandbox: false`. Never interpolate peer data into shell commands.
- Webhooks receive an HTTP POST. Configure `call.headers`, `timeout` in milliseconds and `retry.attempts` as needed. The service verifies TLS certificates and refuses redirects. Receivers should deduplicate deliveries by event ID.

### API clients and Soularr

Set the slskd host to the service URL and supply `X-API-Key`. For the default URL, list routes with the reader key from the example.

```sh
curl -fsS -H "X-API-Key: $BRIDGE_READER_KEY" \
  http://127.0.0.1:5035/api/v0/bridge/capabilities
```

A configured `url_base` precedes `/api/v0`. The compatibility version is 0.26.2. Routes cover application state, global searches, public directory lookups, grouped downloads, batches, cancellation, scoped cleanup and sending private or joined-room messages. Administration, JWT sign-in and remote file management are unavailable.

For Soularr, give a dedicated consumer `[search, browse, download]` and set `downloads` to an absolute path. Soularr and Lidarr must see the same files at their respective configured paths. Non-batch downloads use the remote folder basename. Duplicate requests and existing destinations are rejected. Keep the consumer name stable across restarts. Cleanup hides only that consumer’s completed records and leaves files and desktop transfers alone.

Searches can add desktop tabs and history entries. Directory lookups use a bounded public-share browse. Large responses can exceed the limit. A desktop crash can lose events before handoff. The service flags uncertain deliveries and avoids repeating unconfirmed writes.

## Optional daemon patch

```sh
nix-build daemon -o result-hooks
```

The [source overlay](daemon/) filters incoming room and private messages before storage and push notifications. It also intercepts outgoing chat and global search text.

Set `SOULBRIDGE_URL=http://127.0.0.1:5035/decision` and a fresh `SOULBRIDGE_KEY` in the daemon environment. Give the bridge the same key and set `decision_env: SOULBRIDGE_KEY` in its profile. Run the patched daemon in place of the stock binary. MultiPaste also needs the bridge REST key and `send` permission.

The daemon waits up to 100 ms for a decision. With `SOULBRIDGE_REQUIRED=1`, a failed decision withholds chat or rejects the search. Otherwise the original action proceeds. The bridge releases child sends only after the daemon accepts the decision.

To roll back, stop the patched daemon, remove the decision settings on both sides and restart the stock binary. This overlay is for local use. See the upstream [license](https://github.com/slskd/slskd/blob/0.26.2/LICENSE) and [fork guide](https://github.com/slskd/slskd/blob/0.26.2/FORKING.md) before distribution.

## Development

Run `nix-shell` and use `python -m soulbridge` from the checkout.

```sh
nix-shell --run 'python -m pytest -q -rs'
nix-shell shell.nix --arg integration true --arg patched true \
  --run 'ruff check soulbridge tests && ruff format --check soulbridge tests && python -m pytest -q -rs'
```

The second command fetches [pinned plugins and clients](tests/sources.nix) and builds the optional daemon. Tests use loopback HTTP, temporary profiles, synthetic peers and a simulated Lidarr. No live Soulseek credentials are needed.
