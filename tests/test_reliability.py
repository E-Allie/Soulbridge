import asyncio
import time

import pytest
from aiohttp import web
from conftest import need, serve, until
from test_native import call, desktop

from soulbridge.common import Store, event, uid


async def test_recovery(tmp_path):
    path = tmp_path / "db"
    first = Store(path)
    item = event("Noop")
    first.submit(item, ["claimed", "pending"])
    first.db.execute("UPDATE jobs SET status='running' WHERE target='claimed'")
    first.db.close()
    after = Store(path)
    after.submit(item, ["claimed", "pending"])
    calls = []

    async def deliver(target, e):
        calls.append((target, e["id"]))

    task = asyncio.create_task(after.pump(deliver))
    await until(lambda: after.status().get("done"))
    assert after.status() == {"done": 1, "unknown": 1}
    assert calls == [("pending", item["id"])]
    assert all(row["data"] is None for row in after.db.execute("SELECT * FROM jobs"))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    after.db.close()


async def test_stale_search(reverse, tmp_path):
    async with serve(reverse) as app, desktop(app, tmp_path):
        a, b = [
            await call(app, "POST", "/searches", dict(searchText="same", searchTimeout=3000))
            for _ in range(2)
        ]
        assert a["token"] != b["token"]
        path = "/searches/" + a["id"]
        await call(app, "PUT", path)
        before = await call(app, "GET", path + "/responses")
        app.api.response(a["token"], {})
        assert (await call(app, "GET", path + "?includeResponses=true"))["responses"] == before
        await call(app, "DELETE", path, status=204)
        await call(app, "GET", path, status=404)
        assert (await call(app, "GET", "/searches/" + b["id"]))["state"] == "InProgress"


async def test_worker_crash_and_restart(cfg, tmp_path):
    need("NICOTINE_SITE")
    custom = tmp_path / "ext"
    custom.mkdir()
    (custom / "PLUGININFO").write_text('Name = "Failure case"')
    (custom / "__init__.py").write_text("""
import os
from pynicotine.pluginsystem import BasePlugin
class Plugin(BasePlugin):
    def incoming_private_chat_event(self, user, line):
        os._exit(2)
""")
    cfg["plugins"] = {"broken": {"path": str(custom), "enabled": True}, "anti_shout": {"enabled": True}}
    async with serve(cfg) as app:
        host = app.slskd
        host.submit(
            event("PrivateMessageReceived", message=dict(username="peer", message="HELLO WORLD HERE"))
        )
        await until(lambda: host.view)
        assert host.view[0]["args"][-1] == "Hello world here [as]"
        assert "broken" in host.errors
        await host.control(dict(op="reload", name="broken"))
        assert "broken" not in host.errors


async def test_settings_timers_and_sandbox(cfg, tmp_path):
    need("NICOTINE_SITE")
    code = tmp_path / "addon"
    code.mkdir()
    (code / "PLUGININFO").write_text('Name = "Counter"')
    secret = tmp_path / "private"
    secret.write_text("private")
    (code / "__init__.py").write_text(
        """
import os
from pynicotine.pluginsystem import BasePlugin
from pynicotine.events import events
from .addition import step
class Plugin(BasePlugin):
    def __init__(self):
        self.settings={"count":0}
        self.metasettings={"count":{"type":"integer","minimum":0}}
        self.commands={"count":{"callback":self.get_count,"aliases":["cnt"]}}
    def init(self):
        assert "TEST_KEY" not in os.environ
        assert not os.path.exists("""
        + repr(str(secret))
        + """)
        events.schedule(.02,self.inc)
    def inc(self):
        self.settings["count"]+=step
    def get_count(self,args):
        self.output(str(self.settings["count"]))
"""
    )
    (code / "addition.py").write_text("step=1")
    cfg["plugins"] = {"extension": dict(path=str(code), enabled=True)}
    async with serve(cfg) as app:
        await asyncio.sleep(0.55)
        answer = await app.slskd.control(dict(op="command", command="cnt", args=""))
        assert answer["output"] == ["1"]
    async with serve(cfg) as app:
        await asyncio.sleep(0.55)
        answer = await app.slskd.control(dict(op="command", command="count", args=""))
        assert answer["output"] == ["2"]


async def test_retry_and_target_isolation(reverse):
    delivered = []

    async def handler(req):
        delivered.append((req.path, (await req.json())["id"]))
        return web.Response(status=500 if len(delivered) == 1 else 200)

    webapp = web.Application()
    webapp.router.add_post("/{name}", handler)
    runner = web.AppRunner(webapp)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    base = f"http://127.0.0.1:{runner.addresses[0][1]}"
    reverse["integrations"] = dict(
        webhooks={
            k: dict(enabled=True, on=["Any"], retry={"attempts": 2}, call=dict(url=base + "/" + k))
            for k in ["one", "two"]
        }
    )
    try:
        async with serve(reverse) as app:
            e = event("Noop")
            app.targets.submit(app.store, e)
            app.targets.submit(app.store, e)
            await until(lambda: app.store.status().get("done") == 2)
            assert delivered == [(k, e["id"]) for k in ("/one", "/one", "/two")]
    finally:
        await runner.cleanup()


async def test_group_and_move_failure(reverse, tmp_path):
    async with serve(reverse) as app:
        emitted = []
        app.targets.submit = lambda store, item: emitted.append(item)

        def make(name):
            return dict(user="p", filename="album\\" + name, direction="Download", status="Queued", size=3)

        async def finish(name, ok):
            file = tmp_path / name
            if ok:
                file.write_bytes(b"123")
            await app.native.consume(
                {
                    **make(name),
                    "kind": "finished",
                    "eid": uid(),
                    "time": time.time(),
                    "real": str(file),
                    "info": {},
                }
            )

        for f in ("a", "b"):
            await app.native.consume(dict(kind="progress", **make(f)))
        await finish("a", True)
        await finish("b", False)
        assert [e["type"] for e in emitted] == ["DownloadFileComplete"]
        await app.native.consume(dict(kind="progress", **make("b")))
        await finish("b", True)
        assert [e["type"] for e in emitted] == [
            "DownloadFileComplete",
            "DownloadFileComplete",
            "DownloadDirectoryComplete",
        ]


async def test_no_shell_by_default(reverse):
    reverse["integrations"] = {
        "scripts": {"bad": {"on": ["Any"], "enabled": True, "run": {"command": "exit 0"}}}
    }
    with pytest.raises(ValueError, match="trusted_shell"):
        async with serve(reverse):
            pytest.fail("trusted shell not enabled")


async def test_auth_control_and_bad_input(reverse):
    async with serve(reverse) as app:
        await call(app, "GET", "/application/status", status=404)
        await call(app, "GET", "/application", status=503)
        await call(
            app,
            "POST",
            "/transfers/downloads/batches",
            dict(username="peer", files=[dict(filename="a", size=-1)]),
            status=400,
        )
        assert (await call(app, "GET", "/application/version")) == "0.26.2"
        for k in ("host.sock", "control.sock"):
            assert (app.root / k).stat().st_mode & 0o777 == 0o600
        with pytest.raises(BlockingIOError):
            async with serve(reverse):
                pytest.fail("two services must not share the state directory")


async def test_restart_reconciles_active_transfer(reverse, tmp_path):
    async with serve(reverse) as first:
        async with desktop(first, tmp_path):
            entry = dict(filename="Album\\queued.flac", size=16)
            response = await call(first, "POST", "/transfers/downloads/peer", [entry], status=201)
            tid = response["enqueued"][0]["id"]
            await first.close()
            async with serve(reverse) as second:
                await until(lambda: second.api.link.writer and not second.native.background)
                route = "/transfers/downloads/peer/" + tid
                assert (await call(second, "GET", route))["state"] == "Queued, Locally"
                await call(second, "DELETE", route, status=204)
                assert (await call(second, "GET", route))["state"] == "Completed, Cancelled"


async def test_command_permissions(cfg, tmp_path):
    need("NICOTINE_SITE")
    d = tmp_path / "demo"
    d.mkdir()
    (d / "PLUGININFO").write_text('Name="Local command"')
    (d / "__init__.py").write_text("""
from pynicotine.pluginsystem import BasePlugin
class Plugin(BasePlugin):
    def __init__(self):
        self.commands={"example":{"parameters":["<text>"],"callback":self.run}}
    def run(self,args,**kw):
        self.output(args)
        self.send_private("peer",args)
""")
    cfg["plugins"] = {"demo": {"path": str(d), "enabled": True}}
    async with serve(cfg) as app:
        result = await app.slskd.control(dict(op="command", command="example", args="hello"))
        assert result["output"] == ["hello"]
        assert app.slskd.errors["demo"] == "permission denied: send"
        result = await app.slskd.control(dict(op="command", command="example", args=""))
        assert not result["ok"] and "Missing" in result["output"][0]


async def test_bad_settings(cfg):
    need("NICOTINE_SITE")
    cfg["plugins"] = {"anti_shout": {"enabled": True, "settings": {"maxscore": 3.5}}}
    with pytest.raises(RuntimeError, match="invalid value"):
        async with serve(cfg):
            pytest.fail("accepted a setting out of bounds")
