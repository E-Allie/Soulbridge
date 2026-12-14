import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from aiohttp import web

from soulbridge.service import Service

KEY = "integration-test-key-123456"

# Same consumer for the upstream daemon and the Nicotine+ adapter.
SCRIPT = """import os, pathlib, json
data = json.loads(os.environ["SLSKD_SCRIPT_DATA"])
assert data["version"] == 0 and data["type"] == "DownloadFileComplete"
assert data["localFilename"] and data["remoteFilename"] and isinstance(data["transfer"],dict)
pathlib.Path.home().joinpath("event").write_text(json.dumps(data))
"""


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setenv("TEST_KEY", KEY)
    monkeypatch.setenv("OTHER_KEY", KEY + "2")


@pytest.fixture
def cfg(tmp_path):
    return {
        "state_dir": str(tmp_path / "service"),
        "port": 0,
        "host": "slskd",
        "url": "http://127.0.0.1:1",
        "webhook_env": "TEST_KEY",
        "username": "self",
        "path_map": {"/music": str(tmp_path / "music")},
        "plugins": {},
    }


@pytest.fixture
def reverse(cfg, tmp_path):
    return {
        **cfg,
        "host": "nicotine",
        "downloads": str(tmp_path / "downloads"),
        "path_map": None,
        "clients": {
            "one": dict(key_env="TEST_KEY", allow=["search", "browse", "send", "download"]),
            "other": dict(key_env="OTHER_KEY", allow=["download"]),
        },
    }


@asynccontextmanager
async def serve(cfg):
    service = Service(cfg)
    try:
        await service.start()
        service.base = f"http://127.0.0.1:{service.port}"
        yield service
    finally:
        await service.close()


async def until(fn, seconds=4):
    async with asyncio.timeout(seconds):
        while not fn():
            await asyncio.sleep(0.02)


@asynccontextmanager
async def receiver():
    received = []

    async def receive(request):
        received.append((request.path, await request.json()))
        return web.json_response({}, status=201)

    app = web.Application()
    app.router.add_post("/{path:.*}", receive)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}", received
    finally:
        await runner.cleanup()


def need(name):
    if not os.environ.get(name):
        pytest.skip(f"set {name} to the pinned test source")
    return Path(os.environ[name])
