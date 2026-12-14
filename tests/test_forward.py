import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml
from conftest import KEY, SCRIPT, need, receiver, serve, until

from soulbridge.common import event, mapped, under
from soulbridge.plugins import inspect_plugin
from soulbridge.targets import definitions


async def post(app, e, key=KEY):
    async with app.session.post(app.base + "/events", json=e, headers={"X-Soulbridge-Key": key}) as r:
        return r.status


async def test_upload_playlist(cfg, tmp_path):
    need("NICOTINE_SITE")
    cfg["plugins"]["upload_playlist"] = dict(path=str(need("UPLOAD_PLAYLIST")), enabled=True)
    media = tmp_path / "music"
    media.mkdir()
    filename = "tést.flac"
    (media / filename).touch()

    def upload():
        return event(
            "UploadFileComplete",
            transfer={"username": "sam"},
            localFilename="/music/" + filename,
            remoteFilename="share\\" + filename,
        )

    first = upload()
    async with serve(cfg) as srv:
        assert await post(srv, first, "bad") == 401
        assert await post(srv, {**first, "version": 2}) == 400
        assert await post(srv, first) == 202
        await until(lambda: srv.store.status().get("done") == 1)
        answer = await srv.slskd.control(dict(op="command", command="playlist-path", args=""))
        playlist = Path(answer["output"][0])
        assert str(media / filename) in playlist.read_text()
        assert playlist.read_text().count(str(media / filename)) == 1
        assert await post(srv, first) == 202
    async with serve(cfg) as srv:
        assert await post(srv, first) == 202
        assert await post(srv, upload()) == 202
        await until(lambda: srv.store.status().get("done") == 2)
        # The plugin has a unique index on (peer, virtual path, real path).
        assert playlist.read_text().count(str(media / filename)) == 1
        assert await post(srv, {**upload(), "transfer": {"username": "second"}}) == 202
        await until(lambda: srv.store.status().get("done") == 3)
        assert playlist.read_text().count(str(media / filename)) == 2


async def test_filters_local_view_and_split(cfg):
    need("NICOTINE_SITE")
    cfg["plugins"] = {
        "anti_shout": {"enabled": True},
        "spamfilter": {"enabled": True, "settings": {"badprivatephrases": ["stop"]}},
        "multipaste": {"enabled": True, "allow": ["send"]},
    }
    async with receiver() as (url, received):
        cfg.update(url=url)
        async with serve(cfg) as srv:
            host = srv.slskd
            host.key = KEY
            for message in ("HELLO EVERYONE", "stop", "stop again"):
                assert (
                    await post(
                        srv,
                        event(
                            "RoomMessageReceived",
                            message=dict(
                                username="Sam", roomName="lobby", message=message, direction="Out"
                            ),
                        ),
                    )
                    == 202
                )
            await until(lambda: srv.store.status().get("done") == 3)
            assert list(host.view) == [
                dict(kind="incoming_public_chat", args=["lobby", "Sam", "Hello everyone [as]"])
            ]
            assert not await host.control(dict(op="send", text="one\ntwo", user="peer"))
            assert received == [("/api/v0/conversations/peer", m) for m in ("one", "two")]
            await host.control(dict(op="disable", name="anti_shout"))
            assert "anti_shout" not in host.workers
            await host.control(dict(op="reload", name="anti_shout"))
            assert len(host.workers) == 3


async def test_auto_reply(cfg):
    need("NICOTINE_SITE")
    cfg["plugins"] = {
        "auto_reply": dict(
            path=str(need("AUTO_REPLY")),
            enabled=True,
            allow=["send"],
            settings={"private_replies": "ping=pong {sender}", "check_update": False},
        )
    }
    async with receiver() as (url, received):
        cfg["url"] = url
        async with serve(cfg) as srv:
            srv.slskd.key = KEY
            for user, replay in [("sam", False), ("sam", False), ("self", False), ("tim", True)]:
                await post(
                    srv,
                    event(
                        "PrivateMessageReceived",
                        message=dict(username=user, message="ping", id=4, wasReplayed=replay),
                    ),
                )
            await until(lambda: srv.store.status().get("done") == 4)
            assert received == [("/api/v0/conversations/sam", "pong sam")]


def test_inspection():
    root = need("NICOTINE_SITE") / "pynicotine/plugins"
    assert "upload_queued_notification" in inspect_plugin(root / "leech_detector")["unsupported"]
    assert "core.now_playing.get_np" in inspect_plugin(root / "now_playing_search")["unsupported"]
    assert "incoming_private_chat_event" in inspect_plugin(root / "anti_shout")["limited"]


def test_paths(tmp_path):
    for f in ["../a", "a\\..\\b", "a\nx", "/tmp/x", "C:\\music", "a//b"]:
        with pytest.raises(ValueError):
            under(tmp_path, f)
    (tmp_path / "link").symlink_to("/tmp")
    with pytest.raises(ValueError):
        mapped("/share/link/file", {"/share": str(tmp_path)})
    with pytest.raises(ValueError):
        mapped("/share/a/b", {"/share": str(tmp_path), "/share/a": str(tmp_path)})


def test_import(tmp_path):
    file = tmp_path / "config.yml"
    file.write_text(
        "soulseek: {password: no}\nintegrations:\n  webhooks:\n    receiver:\n      on: [Any]\n      enabled: true\n"
    )
    data = definitions(file)
    assert data == dict(scripts={}, webhooks=dict(receiver=dict(on=["Any"], enabled=False)))


async def test_real_slskd(cfg, tmp_path, unused_tcp_port_factory):
    need("NICOTINE_SITE")
    exe = os.environ.get("TEST_SLSKD") or shutil.which("slskd")
    if not exe:
        pytest.skip("slskd needed")
    port = unused_tcp_port_factory()
    cfg.update(url=f"http://127.0.0.1:{port}", plugins={"anti_shout": {"enabled": True}})
    async with serve(cfg) as srv:
        home = tmp_path / "slskd"
        home.mkdir()
        settings = {
            "integrations": {
                "webhooks": {
                    "bridge": {
                        "on": ["RoomMessageReceived"],
                        "call": {
                            "url": srv.base + "/events",
                            "headers": [{"name": "X-Soulbridge-Key", "value": KEY}],
                        },
                    }
                }
            }
        }
        (home / "scripts").mkdir()
        (home / "scripts" / "accept.py").write_text(SCRIPT)
        settings["integrations"]["scripts"] = {
            "a": {
                "on": ["DownloadFileComplete"],
                "run": {"executable": sys.executable, "arglist": ["accept.py"]},
            }
        }
        (home / "slskd.yml").write_text(yaml.safe_dump(settings))
        proc = await asyncio.create_subprocess_exec(
            exe,
            "--app-dir",
            str(home),
            "--http-ip-address",
            "127.0.0.1",
            "--http-port",
            str(port),
            "--slsk-address",
            "127.0.0.1",
            "--slsk-listen-ip-address",
            "127.0.0.1",
            "--slsk-listen-port",
            str(unused_tcp_port_factory()),
            "--no-connect",
            "--no-version-check",
            "--no-share-scan",
            "--no-https",
            "--no-disk-logger",
            "--no-config-watch",
            "--no-logo",
            "--api-key",
            KEY,
            env={"HOME": str(home), "PATH": os.environ["PATH"]},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        host = srv.slskd
        host.key = KEY
        try:
            for _ in range(150):
                if proc.returncode is not None:
                    pytest.fail((await proc.stdout.read()).decode()[-1500:])
                try:
                    version = await host.rest("/application/version")
                    break
                except Exception:
                    await asyncio.sleep(0.1)
            else:
                pytest.fail("slskd did not start")
            assert version.startswith("0.26.2")
            from soulbridge.hubs import listen

            for hub in ("application", "search"):
                host.tasks.append(asyncio.create_task(listen(host, hub)))
            await until(lambda: host.hubs == {"application", "search"})
            await host.history()
            await host.rest("/events/RoomMessageReceived", "UPPERCASE DEMO ")
            await until(lambda: host.view, 8)
            assert host.view[-1]["args"][-1].endswith("[as]")
            await host.history()
            assert srv.store.status() == {"done": 1}
            await host.rest("/events/DownloadFileComplete", "example")
            await until(lambda: (home / "event").is_file())
            assert json.loads((home / "event").read_text())["localFilename"] == "examplelocal.file"
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 4)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
