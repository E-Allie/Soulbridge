"""slskd event intake, ordered Nicotine+ dispatch and checked REST actions."""

import asyncio
import collections
import json
import time
from datetime import datetime
from urllib.parse import quote

from aiohttp import web

from .common import mapped, matches, secret, uid, under, validate
from .hubs import listen
from .plugins import Worker

CHAT = {"RoomMessageReceived": "public", "PrivateMessageReceived": "private"}
FILE = {
    "DownloadFileComplete": "download_finished_notification",
    "UploadFileComplete": "upload_finished_notification",
}
DECISIONS = {
    "incoming_private_chat_event": 2,
    "incoming_public_chat_event": 3,
    "outgoing_private_chat_event": 2,
    "outgoing_public_chat_event": 2,
    "outgoing_global_search_event": 1,
}


class Slskd:
    def __init__(self, cfg, session, store, root):
        self.cfg, self.session, self.store, self.root = cfg, session, store, root
        self.user = cfg["username"]
        self.url = cfg["url"].rstrip("/") + "/api/v0"
        self.key = secret(cfg["key_env"]) if cfg.get("key_env") else None
        self.inbound = secret(cfg["webhook_env"])
        self.decision = secret(cfg["decision_env"]) if cfg.get("decision_env") else None
        self.workers = {}
        self.lock = asyncio.Lock()
        self.view = collections.deque(maxlen=100)
        self.rate = collections.defaultdict(collections.deque)
        self.staged = {}
        self.seen = collections.deque(maxlen=1000)
        self.online = False
        self.rooms = []
        self.errors = {}
        self.tasks = []
        self.hubs = set()
        self.search_owners = {}
        self.mismatch = False
        self.last_snapshot = None

    async def rest(self, path, body=None):
        if self.mismatch and body is not None:
            raise PermissionError("host account mismatch")
        if not self.key:
            raise PermissionError("REST disabled")
        headers = {"X-API-Key": self.key}
        if self.decision:
            headers["X-Soulbridge-Processed"] = self.decision
        async with self.session.request(
            "GET" if body is None else "POST",
            self.url + path,
            json=body,
            headers=headers,
            allow_redirects=False,
            timeout=8,
        ) as r:
            if not 200 <= r.status < 300 or (
                body is not None and path.startswith("/conversations/") and r.status != 201
            ):
                raise ConnectionError(f"daemon status {r.status}")
            raw = bytearray()
            async for chunk in r.content.iter_chunked(65536):
                if len(raw) + len(chunk) > 8388608:
                    raise ValueError("response too large")
                raw.extend(chunk)
            return json.loads(raw) if raw else None

    async def start(self):
        for name, spec in self.cfg.get("plugins", {}).items():
            if spec.get("enabled") is True:
                await self.enable(name)
        self.tasks.append(asyncio.create_task(self.tick()))
        if self.key:
            self.tasks.append(asyncio.create_task(self.refresh()))
            if self.cfg.get("signalr") is True:
                for hub in ("application", "search"):
                    self.tasks.append(asyncio.create_task(listen(self, hub)))
            if self.cfg.get("poll_seconds"):
                self.tasks.append(asyncio.create_task(self.poll()))

    async def enable(self, name):
        spec = self.cfg["plugins"][name]
        worker = Worker(name, spec, self.cfg, self.root)
        try:
            response = await worker.start()
            await worker.call(dict(kind="snapshot", online=self.online, rooms=self.rooms))
        except BaseException:
            await worker.kill()
            raise
        old = self.workers.get(name)
        self.workers[name] = worker
        if old:
            await old.close(shutdown=False)
        self.errors.pop(name, None)
        await self.actions([(name, a) for a in response["actions"]], 0, [32])

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await asyncio.gather(*(w.close() for w in self.workers.values()))

    async def tick(self):
        while True:
            await asyncio.sleep(0.2)
            async with self.lock:
                for name, w in self.workers.items():
                    if not w.proc or w.proc.returncode is not None:
                        continue
                    try:
                        response = await w.call(dict(kind="tick"))
                        await self.actions([(name, a) for a in response["actions"]], 0, [32])
                    except Exception as exc:
                        self.errors[name] = type(exc).__name__

    async def refresh(self):
        while True:
            try:
                state = await self.rest("/application")
                await self.snapshot(state)
                self.errors.pop("snapshot", None)
            except Exception as exc:
                self.errors["snapshot"] = type(exc).__name__
            await asyncio.sleep(5)

    async def snapshot(self, state):
        online = "LoggedIn" in state["server"]["state"]
        self.mismatch = online and state["user"]["username"] != self.user
        if self.mismatch:
            raise ValueError("host profile mismatch")
        self.last_snapshot = time.monotonic()
        rooms = await self.rest("/rooms/joined") if online else []
        async with self.lock:
            if (self.online, self.rooms) == (online, rooms):
                return
            old = self.online
            self.online, self.rooms = online, rooms
            for w in self.workers.values():
                if w.proc.returncode is None:
                    await w.call(dict(kind="snapshot", online=online, rooms=rooms))
            if online and not old:
                await self.notify("server_connect_notification", [])
            if old and not online:
                await self.notify("server_disconnect_notification", [False])

    async def hub_update(self, hub, target, data):
        if hub == "application" and target == "STATE":
            if ("LoggedIn" in data["server"]["state"]) != self.online:
                await self.snapshot(data)
        elif hub == "search" and target == "RESPONSE":
            async with self.lock:
                name = self.search_owners.get(data["searchId"])
                if name in self.workers:
                    res = await self.workers[name].call(
                        dict(kind="search_result", response=data["response"])
                    )
                    await self.actions([(name, a) for a in res["actions"]], 0, [32])

    async def history(self):
        # Walk overlapping pages until a previously observed event. History is newest first.
        cursor = self.store.get("cursor")
        pending = {}
        for offset in range(0, 2000, 90):
            rows = await self.rest(f"/events?offset={offset}&limit=100")
            if not rows:
                break
            for row in rows:
                if row["id"] == cursor:
                    break
                pending[row["id"]] = row
            else:
                if cursor and len(rows) == 100:
                    continue
            break
        if not cursor and pending:
            self.store.put("cursor", next(iter(pending)))
            return
        if len(pending) >= 1980:
            self.errors["history"] = "gap"
        for row in reversed(list(pending.values())):
            try:
                e = {
                    **json.loads(row["data"]),
                    "id": row["id"],
                    "timestamp": row["timestamp"],
                    "type": row["type"],
                }
                if e["type"] not in CHAT or self.cfg.get("recover_chat") is True:
                    self.submit(e)
            except (ValueError, TypeError, KeyError):
                self.errors["history"] = "invalid event"
            self.store.put("cursor", row["id"])
        if cursor is None and not pending:
            self.store.put("cursor", "empty")

    async def poll(self):
        while True:
            try:
                await self.history()
            except Exception as exc:
                self.errors["history"] = type(exc).__name__
            await asyncio.sleep(max(2, self.cfg["poll_seconds"]))

    def submit(self, e):
        validate(e)
        if self.mismatch:
            raise ValueError("host account mismatch")
        kind = e["type"]
        if kind in FILE:
            targets = [n for n, w in self.workers.items() if FILE[kind] in w.hooks]
        elif kind in CHAT:
            targets = ["@chat"]
        else:
            targets = []
        self.store.submit(e, targets)

    async def webhook(self, req):
        if not matches(req.headers.get("X-Soulbridge-Key"), self.inbound):
            raise web.HTTPUnauthorized()
        self.submit(await req.json())
        return web.Response(status=202)

    async def deliver(self, name, e):
        async with self.lock:
            kind = e["type"]
            if kind in FILE:
                w = self.workers[name]
                path = mapped(e["localFilename"], w.spec.get("path_map", self.cfg.get("path_map", {})))
                result = await w.call(
                    dict(
                        kind="hook",
                        hook=FILE[kind],
                        args=[e["transfer"]["username"], e["remoteFilename"], path],
                    )
                )
                await self.actions([(name, a) for a in result["actions"]], 0, [32])
                return
            m = e["message"]
            user = m["username"]
            if user == self.user or user in self.cfg.get("ignored", []):
                return
            if m.get("id") is not None:
                msgkey = (user, m["id"], m.get("timestamp"))
                if msgkey in self.seen:
                    return
                self.seen.append(msgkey)
            original = [user, m["message"]]
            if kind == "RoomMessageReceived":
                original.insert(0, m["roomName"])
            args = original
            hook = "incoming_" + CHAT[kind] + "_chat"
            silent = (
                m.get("wasReplayed")
                or time.time() - datetime.fromisoformat(e["timestamp"]).timestamp() > 120
            )
            if not self.decision:
                args, children = await self.chain(hook + "_event", original)
                if not silent:
                    await self.actions(children, 0, [32])
            if args:
                args = [*original[:-1], args[-1]]
                self.view.append(dict(kind=hook, args=args))
                await self.notify(hook + "_notification", args, silent=silent)

    async def chain(self, hook, args, strict=False):
        pending = []
        current = args
        for name, w in self.workers.items():
            if hook not in w.hooks:
                continue
            try:
                res = await w.call(dict(kind="hook", hook=hook, args=current))
                pending.extend((name, a) for a in res["actions"])
                rv = res["result"]
                if isinstance(rv, list):
                    if len(rv) != len(args) or not all(isinstance(v, str) for v in rv):
                        raise ValueError("invalid replacement")
                    current = rv
                elif rv == 1:
                    return (args if hook == "outgoing_global_search_event" else None), pending
                elif rv == 0:
                    break
            except Exception as exc:
                self.errors[name] = type(exc).__name__
                if strict or w.spec.get("required"):
                    raise
        return current, pending

    async def notify(self, hook, args, silent=False, depth=0, budget=None):
        _, actions = await self.chain(hook, args)
        if not silent:
            await self.actions(actions, depth, budget if budget is not None else [32])

    async def actions(self, items, depth, budget):
        for name, a in items:
            if depth > 5 or budget[0] <= 0:
                raise ValueError("action budget exceeded")
            budget[0] -= 1
            if name not in self.workers:
                continue
            kind = a["kind"]
            if kind == "echo":
                self.view.append(a)
                continue
            if kind not in self.workers[name].allow:
                self.errors[name] = "permission denied: " + kind
                continue
            if kind == "send":
                await self.send_chat(a, depth + 1, budget)
            elif kind == "search":
                args, child = await self.chain("outgoing_global_search_event", [a["text"]])
                await self.actions(child, depth + 1, budget)
                response = await self.rest("/searches", {"id": uid(), "searchText": args[0]})
                if len(self.search_owners) >= 256:
                    self.search_owners.pop(next(iter(self.search_owners)))
                self.search_owners[response["id"]] = name
                await self.workers[name].call(
                    dict(kind="search_started", token=response["token"], text=args[0])
                )
            elif kind == "browse":
                await self.rest("/users/" + quote(a["user"], safe="") + "/browse")
            elif kind == "download":
                under(self.root, a["filename"])
                result = await self.rest(
                    "/transfers/downloads/batches",
                    dict(
                        id=uid(), username=a["user"], files=[dict(filename=a["filename"], size=a["size"])]
                    ),
                )
                if result.get("failures"):
                    self.errors[name] = "download failed"

    async def send_chat(self, msg, depth=0, budget=None):
        public = "room" in msg
        hook = "outgoing_" + ("public" if public else "private") + "_chat"
        target = msg["room" if public else "user"]
        if not target or not isinstance(msg["text"], str) or len(msg["text"]) > 4096:
            raise ValueError()
        args, children = await self.chain(hook + "_event", [target, msg["text"]], strict=True)
        budget = budget if budget is not None else [32]
        await self.actions(children, depth, budget)
        if not args:
            return False
        target, text = args
        if not target or target in (".", "..") or len(target) > 500 or len(text) > 4096:
            raise ValueError("invalid target or message length")
        if target == self.user or target in self.cfg.get("ignored", []):
            raise ValueError("refusing self/ignored target")
        recent = self.rate[target]
        while recent and recent[0] < time.monotonic() - 30:
            recent.popleft()
        if len(recent) >= 8:
            raise OverflowError()
        recent.append(time.monotonic())
        part = quote(target, safe="")
        await self.rest("/rooms/joined/" + part + "/messages" if public else "/conversations/" + part, text)
        await self.notify(hook + "_notification", args, depth=depth, budget=budget)
        return True

    async def decide(self, req):
        if not matches(req.headers.get("X-Soulbridge-Key"), self.decision):
            raise web.HTTPUnauthorized()
        m = await req.json()
        async with self.lock:
            self.staged = {k: v for k, v in self.staged.items() if v[0] > time.monotonic()}
            if "commit" in m:
                _, actions = self.staged.pop(m["commit"])
                await self.actions(actions, 0, [32])
                return web.json_response({})
            hook, args = m["hook"], m["args"]
            if len(args) != DECISIONS[hook] or not all(isinstance(s, str) for s in args):
                raise ValueError()
            try:
                async with asyncio.timeout(0.085):
                    args, actions = await self.chain(hook, args, strict=True)
            except (RuntimeError, ConnectionError, asyncio.IncompleteReadError) as exc:
                raise web.HTTPServiceUnavailable() from exc
            nonce = uid()
            if actions:
                self.staged[nonce] = (time.monotonic() + 2, actions)
            return web.json_response(dict(args=args, commit=nonce if actions else None))

    async def control(self, msg):
        async with self.lock:
            op = msg["op"]
            if op == "status":
                return dict(
                    snapshot_age=(
                        round(time.monotonic() - self.last_snapshot) if self.last_snapshot else None
                    ),
                    hubs=sorted(self.hubs),
                    view=list(self.view),
                    errors=self.errors,
                    online=self.online,
                    workers={
                        k: dict(commands=w.commands, hooks=w.hooks, running=w.proc.returncode is None)
                        for k, w in self.workers.items()
                    },
                )
            if op == "reload":
                await self.enable(msg["name"])
                return True
            if op == "disable":
                await self.workers.pop(msg["name"]).close(shutdown=False)
                return True
            if op == "send":
                return await self.send_chat(msg)
            if op == "command":
                source = "chatroom" if msg.get("room") else "private_chat" if msg.get("user") else "cli"
                for name, w in self.workers.items():
                    if msg["command"] in w.commands[source]:
                        res = await w.call({**msg, "kind": "command"})
                        await self.actions([(name, a) for a in res["actions"]], 0, [32])
                        return dict(
                            plugin=name,
                            ok=res["result"],
                            output=[a["text"] for a in res["actions"] if a["kind"] == "echo"],
                        )
                raise ValueError("unknown command")
            raise ValueError("unknown operation")
