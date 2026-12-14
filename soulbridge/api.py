"""slskd 0.26.2 API v0 compatibility routes for a connected Nicotine+ instance."""

import asyncio
import contextlib
import time
import uuid
from pathlib import Path

from aiohttp import web

from .common import matches, now, secret, uid, under

OWNER = web.RequestKey("owner", str) if hasattr(web, "RequestKey") else "owner"


def identifier(data):
    return str(uuid.UUID(data["id"])) if data.get("id") else uid()


def public(obj):
    return {k: v for k, v in obj.items() if not k.startswith("_") and v is not None}


def positive(n):
    if type(n) is not int or n < 0 or n > 2**63 - 1:
        raise ValueError()
    return n


class API:
    def __init__(self, cfg, link, store):
        self.link, self.store = link, store
        if cfg.get("downloads") and not Path(cfg["downloads"]).is_absolute():
            raise ValueError("downloads must be an absolute path")
        self.root = Path(cfg["downloads"]).resolve() if cfg.get("downloads") else None
        self.keys = {
            name: (secret(v["key_env"]), set(v.get("allow", [])))
            for name, v in cfg.get("clients", {}).items()
        }
        self.searches = {}
        self.tokens = {}
        self.transfers = store.get("transfers", {})
        self.batches = store.get("batches", {})
        self.browse = {}
        self.cache = {}
        if len(set(k for k, _ in self.keys.values())) != len(self.keys):
            raise ValueError("assign distinct keys per API consumer")
        self.changing = asyncio.Lock()
        self.tasks = set()
        self.routes = []

    def register(self, app, base):
        def route(method, path, scope, handler):
            async def bound(req):
                for owner, (key, rights) in self.keys.items():
                    if matches(req.headers.get("X-API-Key"), key):
                        if scope and scope not in rights:
                            raise web.HTTPForbidden()
                        req[OWNER] = owner
                        return await handler(req)
                raise web.HTTPUnauthorized()

            self.routes.append(method + " " + path)
            app.router.add_route(method, base + "/api/v0" + path, bound)

        for path in ("/application", "/application/version", "/bridge/capabilities"):
            route("GET", path, None, self.application)
        for method, path in [
            ("GET", ""),
            ("POST", ""),
            ("GET", "/{id}"),
            ("GET", "/{id}/responses"),
            ("PUT", "/{id}"),
            ("DELETE", "/{id}"),
        ]:
            route(method, "/searches" + path, "search", self.search)
        route("POST", "/users/{user}/directory", "browse", self.directory)
        route("GET", "/users/{user}/browse", "browse", self.directory)
        for path in ("/conversations/{user}", "/rooms/joined/{room}/messages"):
            route("POST", path, "send", self.send_chat)
        prefix = "/transfers/downloads"
        route("POST", prefix + "/batches", "download", self.enqueue)
        route("GET", prefix + "/batches/{batch}", "download", self.batch)
        route("POST", prefix + "/{user}", "download", self.enqueue)
        route("DELETE", prefix + "/all/completed", "download", self.cleanup)
        route("DELETE", prefix + "/{user}/{id}", "download", self.cancel)
        for path in ("", "/", "/{user}", "/{user}/{id}"):
            route("GET", prefix + path, "download", self.downloads)

    async def application(self, req):
        if req.path.endswith("/version"):
            return web.json_response("0.26.2")
        if req.path.endswith("/capabilities"):
            return web.json_response(
                dict(
                    host="Nicotine+",
                    hostVersion=self.link.version,
                    profile="slskd/0.26.2",
                    routes=self.routes,
                )
            )
        s = await self.link.call("state")
        return web.json_response(
            dict(
                user=dict(username=s["username"]),
                server=dict(state="Connected, LoggedIn" if s["online"] else "Disconnected"),
            )
        )

    async def send_chat(self, req):
        body = await req.json()
        if not isinstance(body, str) or not body.strip() or len(body) > 4096:
            raise ValueError()
        ok = await self.link.call("send", text=body, **dict(req.match_info))
        if not ok:
            raise web.HTTPConflict(text="Host rejected message")
        return web.Response(status=201)

    def detach(self):
        for search in self.searches.values():
            if search["state"] == "InProgress":
                self.end(search, "Errored", False)
        self.cache.clear()
        for future in list(self.browse.values()):
            if not future.done():
                future.set_result(None)
        self.browse.clear()

    def end(self, s, why, notify=True):
        if s["state"] != "InProgress":
            return
        s.update(state="Completed, " + why, endedAt=now(), isComplete=True)
        s["_timer"].cancel()
        token = s["token"]
        self.tokens.pop(token, None)
        if notify:

            async def stop():
                with contextlib.suppress(ConnectionError, TimeoutError):
                    await self.link.call("stop_search", token=token)

            task = asyncio.create_task(stop())
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    def reset(self, s):
        if "_timer" in s:
            s["_timer"].cancel()
        s["_timer"] = asyncio.get_running_loop().call_later(
            s["_options"]["searchTimeout"] / 1000, self.end, s, "TimedOut"
        )

    def response(self, token, r):
        s = self.tokens.get(token)
        if not s:
            return
        o = s["_options"]
        if r["queueLength"] > o["maximumPeerQueueLength"] or r["uploadSpeed"] < o["minimumPeerUploadSpeed"]:
            return
        if len(r["files"]) < o["minimumResponseFileCount"]:
            return
        if o["filterResponses"] and any(v["username"] == r["username"] for v in s["_responses"]):
            return
        files = [public(f) for f in r["files"][: o["fileLimit"] - s["fileCount"]]]
        s["_responses"].append(
            {
                **r,
                "files": files,
                "fileCount": len(files),
                "token": token,
                "lockedFiles": [],
                "lockedFileCount": 0,
            }
        )
        s["fileCount"] += len(files)
        s["responseCount"] += 1
        self.reset(s)
        if s["fileCount"] >= o["fileLimit"] or s["responseCount"] >= o["responseLimit"]:
            self.end(s, "ResponseLimitReached")

    @staticmethod
    def owned(records, req, idx):
        if idx not in records or records[idx]["_owner"] != req[OWNER]:
            raise web.HTTPNotFound()
        return records[idx]

    async def search(self, req):
        owner = req[OWNER]
        if req.method == "POST":
            d = await req.json()
            idx = identifier(d)
            text = d["searchText"]
            if not isinstance(text, str) or not text.strip():
                raise ValueError()
            if idx in self.searches:
                raise web.HTTPConflict()
            opts = {
                k: positive(d.get(k, v))
                for k, v in dict(
                    searchTimeout=15000,
                    responseLimit=100,
                    fileLimit=10000,
                    maximumPeerQueueLength=1000000,
                    minimumPeerUploadSpeed=0,
                    minimumResponseFileCount=1,
                ).items()
            }
            if (
                opts["searchTimeout"] < 5
                or opts["searchTimeout"] > 3600000
                or opts["fileLimit"] > 50000
                or opts["responseLimit"] > 5000
            ):
                raise ValueError()
            opts["filterResponses"] = d.get("filterResponses", True)
            if self.changing.locked():
                raise web.HTTPTooManyRequests()
            async with self.changing:
                if len(self.searches) >= 128:
                    old = next((k for k, v in self.searches.items() if v["state"] != "InProgress"), None)
                    if not old:
                        raise web.HTTPTooManyRequests()
                    del self.searches[old]
                token = await self.link.call("search", text=text)
                s = dict(
                    id=idx,
                    searchText=text,
                    token=token,
                    startedAt=now(),
                    state="InProgress",
                    fileCount=0,
                    lockedFileCount=0,
                    isComplete=False,
                    responseCount=0,
                    _owner=owner,
                    _responses=[],
                    _options=opts,
                )
                self.searches[idx] = self.tokens[token] = s
                self.reset(s)
                return web.json_response(public(s))
        if not req.match_info:
            return web.json_response([public(s) for s in self.searches.values() if s["_owner"] == owner])
        s = self.owned(self.searches, req, req.match_info["id"])
        if req.method in ("PUT", "DELETE"):
            self.end(s, "Cancelled")
            if req.method == "DELETE":
                del self.searches[s["id"]]
                return web.Response(status=204)
            return web.Response()
        if req.path.endswith("/responses"):
            return web.json_response(s["_responses"])
        result = public(s)
        if req.query.get("includeResponses", "").lower() == "true":
            result["responses"] = s["_responses"]
        return web.json_response(result)

    def folders(self, user, data):
        future = self.browse.pop(user, None)
        if future and not future.done():
            if data is not None:
                if len(self.cache) >= 16:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[user] = (time.monotonic() + 30, data)
            future.set_result(data)

    async def directory(self, req):
        user = req.match_info["user"]
        directory = (await req.json())["directory"] if req.method == "POST" else None
        if req.method == "POST" and (not isinstance(directory, str) or not directory):
            raise ValueError()
        until, data = self.cache.get(user, (0, None))
        if time.monotonic() > until:
            fut = self.browse.get(user)
            first = fut is None
            if first:
                fut = self.browse[user] = asyncio.get_running_loop().create_future()
            try:
                if first:
                    await self.link.call("browse", user=user)
                data = await asyncio.wait_for(asyncio.shield(fut), 20)
            finally:
                if first and self.browse.get(user) is fut:
                    self.folders(user, None)
        if data is None or (directory and directory not in data):
            raise web.HTTPNotFound()
        results = []
        for name, files in data.items():
            if directory and name != directory:
                continue
            items = [{**public(f), "filename": f["filename"].split("\\")[-1]} for f in files]
            results.append(dict(name=name, fileCount=len(items), files=items))
        return web.json_response(results if directory else dict(directories=results))

    def save(self):
        self.store.put("transfers", self.transfers)
        self.store.put("batches", self.batches)

    def active(self, m):
        return next(
            (
                v
                for v in self.transfers.values()
                if v["username"] == m["user"] and v["filename"] == m["filename"] and not v.get("endedAt")
            ),
            None,
        )

    def group_ready(self, user, directory, folder):
        return not any(
            v["username"] == user
            and v["filename"].rpartition("\\")[0] == directory
            and v["_folder"] == str(folder)
            and not v.get("endedAt")
            for v in self.transfers.values()
        )

    def status(self, m, removed=False):
        t = self.active(m)
        if not t or (m.get("folder") and m["folder"] != t["_folder"]):
            return
        status = m.get("status")
        if status == "Finished" and not removed:
            # Completion requires a separate confirmed file callback.
            return
        if removed or status in ("Cancelled", "Filtered", "Local file error", "Download folder error"):
            state = "Completed, " + ("Cancelled" if status == "Cancelled" else "Errored")
            t["endedAt"] = now()
        elif status == "Transferring":
            state = "InProgress"
            t.setdefault("startedAt", now())
        elif status == "Queued":
            state = "Queued, Remotely" if m.get("position") else "Queued, Locally"
        else:
            state = "Paused" if status == "Paused" else "Queued, Locally"
        offset = m.get("offset", 0)
        t.update(
            state=state,
            bytesTransferred=offset,
            bytesRemaining=max(0, t["size"] - offset),
            percentComplete=(100 * offset / t["size"] if t["size"] else 0),
            placeInQueue=m.get("position"),
            averageSpeed=m.get("speed", 0),
        )
        self.save()

    def finished(self, m, size):
        t = self.active(m)
        if not t:
            return None
        expected = Path(t["_folder"]) / t["filename"].split("\\")[-1]
        if size != t["size"] or Path(m["real"]).resolve() != expected:
            self.status(m, removed=True)
            return None
        t.update(
            state="Completed, Succeeded",
            endedAt=now(),
            bytesRemaining=0,
            bytesTransferred=size,
            percentComplete=100,
        )
        self.save()
        return public(t)

    async def reconcile(self):
        for t in list(self.transfers.values()):
            if t.get("endedAt"):
                continue
            try:
                m = await self.link.call(
                    "reconcile",
                    user=t["username"],
                    filename=t["filename"],
                    size=t["size"],
                    folder=t["_folder"],
                )
            except (TimeoutError, ConnectionError):
                return
            if m and m["status"] != "Finished":
                t["_hidden"] = False
                self.status(m)
            else:
                t.update(state="Completed, Errored", endedAt=now())
                self.save()

    async def enqueue(self, req):
        if not self.root:
            raise web.HTTPForbidden()
        is_batch = "user" not in req.match_info
        d = await req.json()
        files = d["files"] if is_batch else d
        user = d["username"] if is_batch else req.match_info["user"]
        if (
            not user
            or not isinstance(user, str)
            or len(user) > 500
            or not isinstance(files, list)
            or not 1 <= len(files) <= 1000
        ):
            raise ValueError()
        batch_id = identifier(d) if is_batch else None
        dest = d.get("options", {}).get("destination") if is_batch else None
        if self.changing.locked():
            raise web.HTTPTooManyRequests()
        async with self.changing:
            if batch_id in self.batches:
                raise web.HTTPConflict()
            entries = {}
            for f in files:
                name = f["filename"]
                if not isinstance(name, str) or name in entries or "/" in name:
                    raise ValueError()
                under(self.root, name)
                destination = (
                    dest if dest is not None else (name.split("\\")[-2] if "\\" in name else "_files")
                )
                folder = under(self.root, destination)
                entries[name] = (positive(f["size"]), destination, folder)
            if is_batch:
                self.batches[batch_id] = dict(
                    id=batch_id,
                    username=user,
                    searchId=d.get("searchId"),
                    options=d.get("options", {}),
                    _owner=req[OWNER],
                )
                self.save()
            accepted, failed = [], []
            for name, (size, destination, folder) in entries.items():
                ident = uid()
                m = dict(user=user, filename=name)
                if (
                    self.active(m)
                    or any(
                        v["_folder"] == folder
                        and v["filename"].split("\\")[-1] == name.split("\\")[-1]
                        and not v.get("endedAt")
                        for v in self.transfers.values()
                    )
                    or (Path(folder) / name.split("\\")[-1]).exists()
                ):
                    failed.append(dict(filename=name, message="Duplicate transfer or existing destination"))
                    continue
                t = self.transfers[ident] = dict(
                    id=ident,
                    username=user,
                    filename=name,
                    size=size,
                    direction="Download",
                    batchId=batch_id,
                    state="Requested",
                    requestedAt=now(),
                    bytesTransferred=0,
                    bytesRemaining=size,
                    _owner=req[OWNER],
                    _folder=folder,
                    _hidden=True,
                )
                self.save()
                try:
                    result = await self.link.call(
                        "enqueue", **m, id=ident, size=size, root=str(self.root), destination=destination
                    )
                except (TimeoutError, ConnectionError):
                    t["state"] = "Unknown"
                    self.save()
                    raise
                if not result:
                    del self.transfers[ident]
                    failed.append(dict(filename=name, message="Host declined transfer"))
                else:
                    t.update(_hidden=False, enqueuedAt=now())
                    self.status(result)
                    accepted.append(public(t))
                self.save()
            if is_batch:
                return web.json_response(
                    dict(batch=self.batch_result(batch_id), failures=failed),
                    status=201 if not failed else 207 if accepted else 200,
                )
            return web.json_response(dict(enqueued=accepted, failed=failed), status=201)

    def batch_result(self, batch):
        return dict(
            **public(self.batches[batch]),
            transfers=[
                public(t) for t in self.transfers.values() if t["batchId"] == batch and not t["_hidden"]
            ],
        )

    async def batch(self, req):
        b = self.owned(self.batches, req, req.match_info["batch"])
        return web.json_response(self.batch_result(b["id"]))

    def lookup(self, req):
        t = self.owned(self.transfers, req, req.match_info["id"])
        if t["username"] != req.match_info["user"] or t["_hidden"]:
            raise web.HTTPNotFound()
        return t

    async def downloads(self, req):
        if "id" in req.match_info:
            return web.json_response(public(self.lookup(req)))
        user = req.match_info.get("user")
        grouped = {}
        for t in self.transfers.values():
            if t["_owner"] != req[OWNER] or t["_hidden"] or (user and t["username"] != user):
                continue
            grouped.setdefault(t["username"], {}).setdefault(t["filename"].rpartition("\\")[0], []).append(
                public(t)
            )
        result = [
            dict(
                username=u,
                directories=[dict(directory=d, files=f, fileCount=len(f)) for d, f in dirs.items()],
            )
            for u, dirs in grouped.items()
        ]
        if user and not result:
            raise web.HTTPNotFound()
        return web.json_response(result[0] if user else result)

    async def cancel(self, req):
        t = self.lookup(req)
        if not t.get("endedAt"):
            if not await self.link.call("cancel", id=t["id"]):
                raise web.HTTPConflict()
            t.update(state="Completed, Cancelled", endedAt=now())
        if req.query.get("remove", "").lower() == "true":
            t["_hidden"] = True
        self.save()
        return web.Response(status=204)

    async def cleanup(self, req):
        for t in self.transfers.values():
            if t["_owner"] == req[OWNER] and t.get("endedAt"):
                t["_hidden"] = True
        self.save()
        return web.Response(status=204)
