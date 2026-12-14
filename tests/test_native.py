import asyncio
import json
import shutil
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from conftest import KEY, SCRIPT, need, receiver, serve, until

from soulbridge import service
from soulbridge.common import uid


@asynccontextmanager
async def desktop(app, tmp):
    need("NICOTINE_SITE")
    home = tmp / "profile"
    (home / "plugins").mkdir(parents=True)
    shutil.copytree(Path(service.__file__).parent / "host", home / "plugins/soulbridge_host")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).with_name("desktop.py")),
        str(app.root / "host.sock"),
        cwd=home,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await until(lambda: app.api.link.writer or proc.returncode is not None)
        assert proc.returncode is None, (await proc.stderr.read()).decode()
        assert (await app.api.link.call("state"))["online"]
        yield
    finally:
        (home / "stop").touch()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        assert proc.returncode == 0, (await proc.stderr.read()).decode()


async def call(srv, method, path, data=None, key=KEY, status=200):
    async with srv.session.request(
        method, srv.base + "/api/v0" + path, json=data, headers={"X-API-Key": key}
    ) as r:
        text = await r.text()
        assert r.status == status, (path, r.status, text)
        return json.loads(text) if text and status < 300 else None


async def test_each_consumer(reverse, tmp_path):
    async with receiver() as (url, received):
        script = tmp_path / "scripts"
        script.mkdir()
        (script / "accept.py").write_text(SCRIPT)
        reverse.update(
            scripts_dir=str(script),
            integrations={
                "webhooks": {"a": {"enabled": True, "on": ["Any"], "call": {"url": url}}},
                "scripts": {
                    "a": {
                        "enabled": True,
                        "on": ["DownloadFileComplete"],
                        "run": {"executable": sys.executable, "arglist": ["accept.py"]},
                    }
                },
            },
        )
        async with serve(reverse) as app, desktop(app, tmp_path):
            search = await call(app, "POST", "/searches", dict(searchText="Example", searchTimeout=200))
            await until(lambda: app.api.searches[search["id"]]["responseCount"] == 1)
            res = await call(app, "GET", "/searches/" + search["id"] + "/responses")
            file = res[0]["files"][0]
            assert file["filename"] == r"share\Example\Demo.wav"
            assert file["sampleRate"] == 16000
            directories = await call(app, "POST", "/users/peer/directory", dict(directory=r"share\Example"))
            assert directories[0]["files"][0]["filename"] == "Demo.wav"
            result = await call(app, "POST", "/transfers/downloads/peer", [file], status=201)
            assert len(result["enqueued"]) == 1
            await until(lambda: app.store.status().get("done") == 3)
            first = json.loads((app.root / "script-data/a/event").read_text())
            assert first == received[0][1]
            assert received[1][1]["type"] == "DownloadDirectoryComplete"
            assert Path(first["localFilename"]).read_bytes().startswith(b"RIFF")
            status = await call(app, "GET", "/transfers/downloads/peer/" + result["enqueued"][0]["id"])
            assert first["transfer"] == status
            assert status["state"] == "Completed, Succeeded"


async def test_soularr(reverse, tmp_path):
    need("SOULARR")
    need("SLSKD_API")
    Path(reverse["downloads"]).mkdir()
    async with serve(reverse) as app, desktop(app, tmp_path):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(Path(__file__).with_name("soularr_flow.py")),
            app.base,
            KEY,
            cwd=reverse["downloads"],
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 25)
            assert proc.returncode == 0, out.decode()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


async def test_api_ownership(reverse, tmp_path):
    async with serve(reverse) as app, desktop(app, tmp_path):
        await call(app, "GET", "/application", key="xxx", status=401)
        await call(app, "POST", "/searches", dict(searchText="one"), key=KEY + "2", status=403)
        await call(
            app, "POST", "/transfers/downloads/peer", [dict(filename="bad\\..\\file", size=5)], status=400
        )
        one = dict(filename="folder\\file1", size=3)
        two = dict(filename="folder\\file2", size=4)
        body = dict(id=uid(), username="peer", files=[one])
        path = "/transfers/downloads/batches"
        batch = (await call(app, "POST", path, body, status=201))["batch"]
        await call(app, "POST", path, body, status=409)
        await call(app, "POST", path, {**body, "id": uid(), "files": [one, two]}, status=207)
        assert (await call(app, "POST", path, {**body, "id": uid()}))["failures"]
        tid = batch["transfers"][0]["id"]
        route = "/transfers/downloads/peer/" + tid
        await call(app, "DELETE", route, key=KEY + "2", status=404)
        await call(app, "DELETE", route, status=204)
        assert (await call(app, "GET", route))["state"] == "Completed, Cancelled"
        await call(app, "DELETE", "/transfers/downloads/all/completed", status=204)
        await call(app, "GET", route, status=404)
        assert (await call(app, "GET", "/transfers/downloads/peer"))["directories"][0]["fileCount"] == 1
