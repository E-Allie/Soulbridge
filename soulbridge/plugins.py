import ast
import asyncio
import contextlib
import logging
import os
import re
import sys
from pathlib import Path

from .common import read, send
from .targets import isolated


def inspect_plugin(path):
    path = Path(path)
    info = {}
    for line in (path / "PLUGININFO").read_text().splitlines():
        key, sep, val = line.partition("=")
        if sep:
            with contextlib.suppress(ValueError, SyntaxError):
                expr = ast.parse(val.strip(), mode="eval").body
                if isinstance(expr, ast.Call) and getattr(expr.func, "id", None) == "_":
                    expr = expr.args[0]
                info[key.strip()] = ast.literal_eval(expr)
    imports = set()
    hooks = set()
    needs = set()
    for f in path.rglob("*.py"):
        for n in ast.walk(ast.parse(f.read_text())):
            if isinstance(n, ast.ImportFrom):
                imports.add(n.module or ".")
            if isinstance(n, ast.Import):
                imports.update(a.name for a in n.names)
            if isinstance(n, ast.FunctionDef) and n.name.endswith(("_event", "_notification")):
                hooks.add(n.name)
            if isinstance(n, ast.Attribute):
                value = ast.unparse(n)
                if value.startswith("self.core.") and value.count(".") == 3:
                    needs.add(value[10:])
    if not (path / "__init__.py").is_file():
        raise ValueError("missing plugin entry point")
    unsupported = set()
    if any(i in ("gi", "gtk") or i.startswith(("gi.", "gtk.", "pynicotine.gtkgui")) for i in imports):
        unsupported.add("desktop UI")
    for attr in needs:
        if attr not in {
            "privatechat.send_message",
            "chatrooms.send_message",
            "chatrooms.joined_rooms",
            "userbrowse.browse_user",
            "userbrowse.request_user_shares",
            "downloads.enqueue_download",
            "users.login_username",
            "users.login_status",
            "users.addresses",
            "network_filter.is_user_ignored",
            "network_filter.is_user_ip_ignored",
            "search.do_search",
        }:
            unsupported.add("core." + attr)
    limits = {}
    for h in hooks:
        if h in (
            "outgoing_room_search_event",
            "outgoing_user_search_event",
            "outgoing_wishlist_search_event",
            "outgoing_buddy_search_event",
            "join_chatroom_notification",
            "leave_chatroom_notification",
            "user_join_chatroom_notification",
            "user_leave_chatroom_notification",
        ):
            unsupported.add(h)
        elif h.endswith("_event") or h.startswith("outgoing_"):
            limits[h] = "bridge scope or optional daemon hook"
        elif h in (
            "upload_queued_notification",
            "upload_started_notification",
            "download_started_notification",
            "search_request_notification",
            "distrib_search_notification",
            "user_stats_notification",
            "user_status_notification",
            "public_room_message_notification",
            "user_resolve_notification",
        ):
            unsupported.add(h)
    return dict(
        metadata=info,
        hooks=sorted(hooks),
        imports=sorted(imports),
        requires=sorted(needs),
        unsupported=sorted(unsupported),
        limited=limits,
    )


class Worker:
    def __init__(self, name, spec, cfg, root):
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", name):
            raise ValueError("invalid plugin ID")
        self.name = name
        self.spec = spec
        self.home = (root / "plugins" / name).resolve()
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.site = Path(cfg.get("nicotine_site") or os.environ["NICOTINE_SITE"]).resolve()
        self.path = (
            Path(spec["path"]) if spec.get("path") else self.site / "pynicotine/plugins" / name
        ).resolve()
        report = inspect_plugin(self.path)
        if report["unsupported"] and not spec.get("allow_partial"):
            raise ValueError(f"{name} unsupported: {report['unsupported']}")
        if any(s.startswith("network_filter.") for s in report["requires"]) and "ignored" not in cfg:
            raise ValueError(f"{name} requires explicit ignored list")
        self.init = dict(
            path=str(self.path),
            name=name,
            title=report["metadata"].get("Name", name),
            site=str(self.site),
            user=cfg["username"],
            settings=spec.get("settings", {}),
            ignored=cfg.get("ignored"),
        )
        self.allow = set(spec.get("allow", []))
        if self.allow - {"send", "browse", "search", "download"}:
            raise ValueError(f"{name} has an unknown permission")
        self.proc = None
        self.hooks = []
        self.commands = {}

    async def start(self):
        script = Path(__file__).with_name("worker.py").resolve()
        argv = [sys.executable, "-ISB", str(script)]
        if self.spec.get("sandbox", True):
            mounts = [
                script,
                self.path,
                self.site,
                *[Path(p).resolve() for p in self.spec.get("read_only", [])],
            ]
            argv = isolated(argv, self.home, [p for p in mounts if not p.is_relative_to("/nix/store")])
        self.proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.home,
            env={"HOME": str(self.home), "PATH": os.environ["PATH"], "LANG": "C.UTF-8"},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        ret = await self.call(self.init, timeout=6)
        self.hooks = ret["hooks"]
        self.commands = ret["commands"]
        return ret

    async def call(self, msg, timeout=2):
        if not self.proc or self.proc.returncode is not None:
            raise ConnectionError("worker offline")
        try:
            async with asyncio.timeout(timeout):
                await send(self.proc.stdin, msg)
                response = await read(self.proc.stdout)
        except BaseException:
            await self.kill()
            raise
        if "error" in response:
            raise RuntimeError(f"{self.name} failed: {response['error']} {response.get('detail', '')}")
        return response

    async def kill(self):
        if self.proc and self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()
            await self.proc.wait()

    async def close(self, shutdown=True):
        try:
            if self.proc and self.proc.returncode is None:
                await self.call(dict(kind="stop", shutdown=shutdown))
                await asyncio.wait_for(self.proc.wait(), 1)
        except Exception:
            logging.warning("forced shutdown of %s", self.name)
        finally:
            await self.kill()
