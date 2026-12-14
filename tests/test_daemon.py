"""Exercise the optional C# hooks over real HTTP and a local, synthetic Soulseek session."""

import asyncio
import hashlib
import os
import struct
import time

import pytest
from conftest import KEY, need, serve, until


def uint(n):
    return struct.pack("<I", n)


def string(text):
    data = text.encode()
    return uint(len(data)) + data


def packet(code, body):
    return uint(len(body) + 4) + uint(code) + body


async def test_daemon_decisions(cfg, tmp_path, unused_tcp_port_factory):
    exe = need("PATCHED_SLSKD")
    need("NICOTINE_SITE")
    sent = []
    room_sent = []
    peers = []

    async def server(r, w):
        try:
            while True:
                length, code = struct.unpack("<II", await r.readexactly(8))
                data = await r.readexactly(length - 4)
                if code == 1:
                    checksum = hashlib.md5(b"local-test-only", usedforsecurity=False).hexdigest()
                    w.write(packet(1, b"\1" + string("fixture") + b"\1\0\0\x7f" + string(checksum) + b"\0"))
                    peers.append(w)
                if code == 14:
                    w.write(packet(14, string("lobby") + bytes(20)))
                if code == 13:
                    room_sent.append(data)
                if code == 36:
                    w.write(packet(36, data + bytes(20)))
                if code == 92:
                    w.write(packet(92, uint(0)))
                if code == 22:
                    sent.append(data)
                await w.drain()
        except (EOFError, ConnectionError):
            pass
        finally:
            w.close()

    server_port = unused_tcp_port_factory()
    port = unused_tcp_port_factory()
    cfg.update(
        url=f"http://127.0.0.1:{port}",
        decision_env="OTHER_KEY",
        plugins={
            "anti_shout": {"enabled": True},
            "spamfilter": {"enabled": True, "settings": {"badprivatephrases": ["discard this"]}},
            "multipaste": {"enabled": True, "allow": ["send"]},
        },
    )
    async with await asyncio.start_server(server, "127.0.0.1", server_port), serve(cfg) as app:
        host = app.slskd
        host.key = KEY
        home = tmp_path / "daemon"
        home.mkdir()
        proc = await asyncio.create_subprocess_exec(
            str(exe),
            "--app-dir",
            str(home),
            "--http-ip-address",
            "127.0.0.1",
            "--http-port",
            str(port),
            "--slsk-address",
            "127.0.0.1",
            "--slsk-port",
            str(server_port),
            "--slsk-username",
            "self",
            "--slsk-password",
            "local-test-only",
            "--slsk-no-dnet",
            "--slsk-listen-ip-address",
            "127.0.0.1",
            "--slsk-listen-port",
            str(unused_tcp_port_factory()),
            "--no-version-check",
            "--no-share-scan",
            "--no-https",
            "--no-disk-logger",
            "--no-config-watch",
            "--no-logo",
            "--api-key",
            KEY,
            env={
                "HOME": str(home),
                "PATH": os.environ["PATH"],
                "SOULBRIDGE_URL": app.base + "/decision",
                "SOULBRIDGE_KEY": KEY + "2",
                "SOULBRIDGE_REQUIRED": "1",
            },
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        log = asyncio.create_task(proc.stdout.read())
        try:
            await until(lambda: peers or proc.returncode is not None, 20)
            assert peers
            for _ in range(80):
                try:
                    if "LoggedIn" in (await host.rest("/server"))["state"]:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.1)
            else:
                pytest.fail("daemon did not connect to local peer")

            def private(index, text):
                peers[0].write(
                    packet(
                        22, uint(index) + uint(int(time.time())) + string("tester") + string(text) + b"\1"
                    )
                )

            private(1, "discard this")
            await asyncio.sleep(0.25)
            private(2, "HELLO EVERYONE")
            records = []
            for _ in range(50):
                await asyncio.sleep(0.05)
                try:
                    records = await host.rest("/conversations/tester/messages")
                    if records:
                        break
                except ConnectionError:
                    pass
            assert [e["message"] for e in records] == ["Hello everyone [as]"]
            async with app.session.post(
                cfg["url"] + "/api/v0/conversations/tester", json="one\ntwo", headers={"X-API-Key": KEY}
            ) as r:
                assert r.status == 204
            await until(lambda: len(sent) >= 2)
            await asyncio.sleep(0.1)
            assert sent == [string("tester") + string(text) for text in ["one", "two"]]
            await host.rest("/rooms/joined", "lobby")
            for text in ("discard this", "HELLO EVERYONE"):
                peers[0].write(packet(13, string("lobby") + string("tester") + string(text)))
                await asyncio.sleep(0.12)
            records = await host.rest("/rooms/joined/lobby/messages")
            assert [r["message"] for r in records] == ["Hello everyone [as]"]
            async with app.session.post(
                cfg["url"] + "/api/v0/rooms/joined/lobby/messages",
                json="first\nsecond",
                headers={"X-API-Key": KEY},
            ) as r:
                assert r.status == 204
            await until(lambda: len(room_sent) >= 2)
            assert room_sent == [string("lobby") + string(text) for text in ("first", "second")]
            # A required policy must still withhold messages on service failure.
            await app.runner.cleanup()
            private(3, "withhold")
            await asyncio.sleep(0.2)
            assert len(await host.rest("/conversations/tester/messages")) == 3
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 4)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            print((await log).decode(errors="replace")[-2500:])
