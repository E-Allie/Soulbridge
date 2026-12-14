"""Translate integration definitions without importing the daemon's credentials."""

import asyncio
import json
import os
import re
import signal
from pathlib import Path
from urllib.parse import urlsplit

from .common import EVENTS, load, mapped


def definitions(path):
    source = load(path).get("integrations", {})
    return {
        group: {name: dict(spec, enabled=False) for name, spec in (source.get(group) or {}).items()}
        for group in ("scripts", "webhooks")
    }


def isolated(argv, home, mounts, cwd=None):
    # The optional private directory is the only writable host mount.
    command = [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--cap-drop",
        "ALL",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    for directory in ("/nix/store", "/usr", "/lib", "/lib64", "/bin"):
        if os.path.exists(directory):
            command += ["--ro-bind", directory, directory]
    for path in mounts:
        command += ["--ro-bind", str(path), str(path)]
    command += ["--bind", str(home), str(home), "--chdir", str(cwd or home)]
    return [*command, "--", *argv]


class Targets:
    def __init__(self, cfg, session, root):
        self.session = session
        self.root = Path(root)
        self.specs = {}
        self.roots = cfg.get("path_map")
        self.scripts = Path(cfg.get("scripts_dir", self.root / "scripts")).resolve()
        for group in ("webhooks", "scripts"):
            for name, spec in (cfg.get("integrations", {}).get(group) or {}).items():
                if spec.get("enabled") is not True:
                    continue
                if not re.fullmatch(r"[\w.-]+", name) or name in (".", ".."):
                    raise ValueError("invalid target name")
                on = spec.get("on")
                if not isinstance(on, list) or not on or set(on) - EVENTS - {"Any"}:
                    raise ValueError(f"invalid event filter for {name}")
                if group == "scripts":
                    run = spec["run"]
                    if "command" in run:
                        if not spec.get("trusted_shell") or spec.get("sandbox", True):
                            raise ValueError("shell mode requires trusted_shell and sandbox: false")
                    elif (
                        "args" in run
                        or not isinstance(run.get("arglist", []), list)
                        or not os.path.isabs(run["executable"])
                    ):
                        raise ValueError("use absolute executable and arglist")
                else:
                    url = urlsplit(spec["call"]["url"])
                    if url.scheme not in ("http", "https") or not url.hostname or url.username:
                        raise ValueError("invalid webhook URL")
                self.specs[group + "/" + name] = spec

    def submit(self, store, e):
        targets = [k for k, s in self.specs.items() if "Any" in s["on"] or e["type"] in s["on"]]
        if not targets:
            return
        if self.roots is not None:
            for k in ("localFilename", "localDirectoryName"):
                if k in e:
                    e = {**e, k: mapped(e[k], self.roots)}
        store.submit(e, targets)

    async def deliver(self, target, e):
        spec = self.specs[target]
        data = json.dumps(e, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        if target.startswith("scripts/"):
            await self.script(data, spec, target.split("/")[1])
            return
        call = spec["call"]
        headers = {h["name"]: h["value"] for h in call.get("headers", [])}
        headers["Content-Type"] = "application/json"
        attempts = max(1, min(10, int(spec.get("retry", {}).get("attempts", 1))))
        for attempt in range(attempts):
            try:
                async with asyncio.timeout(min(120, spec.get("timeout", 5000) / 1000)):
                    async with self.session.post(
                        call["url"], data=data, headers=headers, allow_redirects=False
                    ) as r:
                        if not 200 <= r.status < 300:
                            raise ConnectionError("webhook rejected")
                return
            except Exception:
                if attempt == attempts - 1:
                    raise
                await asyncio.sleep(min(5, 0.25 * 2**attempt))

    async def script(self, data, spec, name):
        run = spec["run"]
        if len(data) > 120000:
            raise ValueError("event exceeds environment limit")
        argv = (
            [run.get("executable", "/bin/sh"), "-c", run["command"]]
            if "command" in run
            else [run["executable"], *run.get("arglist", [])]
        )
        self.scripts.mkdir(exist_ok=True, parents=True, mode=0o700)
        home = self.root / "script-data" / name
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        if spec.get("sandbox", True):
            binary = Path(argv[0]).resolve()
            argv[0] = str(binary)
            mounts = [self.scripts, *[Path(x).resolve() for x in spec.get("read_only", [])]]
            if not binary.is_relative_to("/nix/store"):
                mounts.append(binary)
            argv = isolated(argv, home, mounts, cwd=self.scripts)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.scripts,
            env={"HOME": str(home), "PATH": os.environ["PATH"], "SLSKD_SCRIPT_DATA": data},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            async with asyncio.timeout(min(300, spec.get("timeout", 30000) / 1000)):
                if await proc.wait():
                    raise RuntimeError("script failed")
        finally:
            if proc.returncode is None:
                os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
