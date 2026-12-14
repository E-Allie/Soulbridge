import asyncio
import contextlib
import fcntl
import logging
import os
from pathlib import Path

import aiohttp
from aiohttp import web

from .api import API
from .common import Store, address, errors, read, same_user, send
from .native import Link, NativeEvents
from .slskd import Slskd
from .targets import Targets


def state_path(cfg):
    return (
        Path(
            cfg.get(
                "state_dir", os.path.join(os.environ.get("XDG_STATE_HOME", "~/.local/state"), "soulbridge")
            )
        )
        .expanduser()
        .resolve()
    )


class Service:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = state_path(cfg)
        self.app = web.Application(middlewares=[errors], client_max_size=8 * 1024 * 1024)
        self.servers = []
        self.slskd = None
        self.api = None

    async def control(self, reader, writer):
        try:
            if not same_user(writer):
                return
            msg = await asyncio.wait_for(read(reader), 3)
            if msg["op"] == "status":
                data = dict(jobs=self.store.status(), host=self.cfg["host"])
                if self.api:
                    data.update(
                        connected=bool(self.api.link.writer),
                        targets=list(self.targets.specs),
                        event_gaps=self.native.gaps,
                    )
                else:
                    data.update(await self.slskd.control(msg))
            elif self.slskd:
                data = await self.slskd.control(msg)
            else:
                raise ValueError("invalid command for host")
            await send(writer, dict(result=data))
        except Exception as exc:
            with contextlib.suppress(Exception):
                await send(writer, dict(error=str(exc)[:200]))
        finally:
            writer.close()

    async def listen(self, path, handler):
        if path.is_socket():
            path.unlink()
        with address(path) as addr:
            s = await asyncio.start_unix_server(handler, path=addr)
        path.chmod(0o600)
        self.servers.append((s, path))

    async def start(self):
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.root.stat().st_mode & 0o077 or self.root.stat().st_uid != os.getuid():
            raise PermissionError("use a private state directory owned by this user (mode 0700)")
        self.lock = (self.root / "lock").open("a")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.store = Store(self.root / "bridge.sqlite")
        identity = [self.cfg["host"], self.cfg.get("url"), self.cfg.get("username")]
        if self.store.get("identity", identity) != identity:
            raise ValueError("use a separate state directory for this profile")
        self.store.put("identity", identity)
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        if self.cfg["host"] == "slskd":
            self.slskd = Slskd(self.cfg, self.session, self.store, self.root)
            self.app.router.add_post("/events", self.slskd.webhook)
            if self.slskd.decision:
                self.app.router.add_post("/decision", self.slskd.decide)
            await self.slskd.start()
            handler = self.slskd.deliver
        elif self.cfg["host"] == "nicotine":
            link = Link()
            self.api = API(self.cfg, link, self.store)
            self.api.register(self.app, self.cfg.get("url_base", "").rstrip("/"))
            self.targets = Targets(self.cfg, self.session, self.root)
            self.native = NativeEvents(self.api, self.targets, self.store)
            link.consume = self.native.consume
            await self.listen(self.root / "host.sock", link.accept)
            handler = self.targets.deliver
        else:
            raise ValueError("expected host slskd or nicotine")
        self.pump = asyncio.create_task(self.store.pump(handler))
        await self.listen(self.root / "control.sock", self.control)
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, self.cfg.get("bind", "127.0.0.1"), self.cfg.get("port", 5035))
        await self.site.start()
        self.port = self.runner.addresses[0][1]
        logging.info("listening on port %d", self.port)
        return self

    async def close(self):
        if getattr(self, "closed", False):
            return
        self.closed = True
        for server, _ in self.servers:
            server.close()
        if hasattr(self, "runner"):
            await self.runner.cleanup()
        if hasattr(self, "pump"):
            self.pump.cancel()
            await asyncio.gather(self.pump, return_exceptions=True)
        if self.slskd:
            await self.slskd.close()
        if self.api and hasattr(self, "native"):
            for t in list(self.api.tokens):
                self.api.end(self.api.tokens[t], "Cancelled")
            await asyncio.gather(*self.api.tasks, return_exceptions=True)
            if self.api.link.writer:
                self.api.link.writer.close()
            await self.native.close()
        for server, path in self.servers:
            await server.wait_closed()
            path.unlink(missing_ok=True)
        if hasattr(self, "session"):
            await self.session.close()
        if hasattr(self, "store"):
            self.store.db.close()
        if hasattr(self, "lock"):
            self.lock.close()
