import asyncio
import contextlib
import hmac
import json
import os
import re
import socket
import sqlite3
import struct
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import yaml
from aiohttp import web

VERSION = 1
LIMIT = 8 * 1024 * 1024
EVENTS = {
    "DownloadFileComplete",
    "UploadFileComplete",
    "DownloadDirectoryComplete",
    "PrivateMessageReceived",
    "RoomMessageReceived",
    "SoulseekClientConnected",
    "SoulseekClientDisconnected",
    "Noop",
}


def now():
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def uid():
    return str(uuid.uuid4())


def event(kind, **payload):
    return dict(id=uid(), timestamp=now(), version=0, type=kind, **payload)


def validate(e):
    if not isinstance(e, dict) or not isinstance(e.get("type"), str) or e["type"] not in EVENTS:
        raise ValueError("unknown event")
    if e.get("version") != 0 or not isinstance(e.get("id"), str):
        raise ValueError("invalid event envelope")
    uuid.UUID(e["id"])
    if datetime.fromisoformat(e["timestamp"]).tzinfo is None:
        raise ValueError("timestamp requires a timezone")

    def fields(obj, *names):
        if not isinstance(obj, dict) or not all(isinstance(obj.get(k), str) and obj[k] for k in names):
            raise ValueError("missing event fields")

    if e["type"].endswith("FileComplete"):
        fields(e, "localFilename", "remoteFilename")
        fields(e.get("transfer"), "username")
    elif e["type"] == "DownloadDirectoryComplete":
        fields(e, "username", "localDirectoryName", "remoteDirectoryName")
    elif e["type"].endswith("MessageReceived"):
        fields(e.get("message"), "username", "message")
        if e["type"] == "RoomMessageReceived":
            fields(e["message"], "roomName")


def load(path):
    # BaseLoader would turn numbers into strings. Disable only YAML 1.1's yes/no/on/off.
    class Loader(yaml.SafeLoader):
        yaml_implicit_resolvers = {
            k: [(t, p) for t, p in v if t != "tag:yaml.org,2002:bool"]
            for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }

    Loader.add_implicit_resolver(
        "tag:yaml.org,2002:bool", re.compile("^(true|false)$", re.IGNORECASE), list("tTfF")
    )
    data = yaml.load(Path(path).read_text(), Loader=Loader)
    if not isinstance(data, dict):
        raise ValueError("expected a YAML mapping")
    return data


def secret(ref):
    value = os.environ[ref]
    if len(value) < 16 or not value.isascii():
        raise ValueError("keys must be at least 16 ASCII characters")
    return value


def matches(value, key):
    return bool(key and value and hmac.compare_digest(value.encode(), key.encode()))


def under(root, relative):
    root = Path(root).resolve()
    if not relative or any(
        p in ("..", ".", "") or ":" in p or any(ord(i) < 32 for i in p)
        for p in re.split(r"[/\\]", relative)
    ):
        raise ValueError("unsafe relative path")
    path = root.joinpath(*re.split(r"[/\\]", relative)).resolve()
    if not path.is_relative_to(root):
        raise ValueError("outside root")
    return str(path)


def mapped(filename, roots):
    if not isinstance(filename, str) or not filename.startswith("/") or ".." in filename.split("/"):
        raise ValueError("invalid host path")
    paths = []
    for host, guest in roots.items():
        if not Path(host).is_absolute() or not Path(guest).is_absolute():
            raise ValueError("absolute roots required")
        if Path(filename).is_relative_to(host):
            sub = str(Path(filename).relative_to(host))
            paths.append(under(guest, sub) if sub != "." else str(Path(guest).resolve()))
    if len(paths) != 1:
        raise ValueError("missing or ambiguous path mapping")
    return paths[0]


def frame(msg):
    data = json.dumps(msg, allow_nan=False).encode()
    if len(data) > LIMIT:
        raise ValueError("frame too large")
    return struct.pack("!I", len(data)) + data


async def read(reader):
    (size,) = struct.unpack("!I", await reader.readexactly(4))
    if size > LIMIT:
        raise ValueError("frame too large")
    return json.loads(await reader.readexactly(size))


async def send(writer, msg):
    writer.write(frame(msg))
    await writer.drain()


@contextlib.contextmanager
def address(path):
    # Linux sun_path has room for 107 bytes. Keep the same socket inode in deep profiles.
    if len(os.fsencode(path)) < 108:
        yield str(path)
        return
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        yield f"/proc/self/fd/{fd}/{path.name}"
    finally:
        os.close(fd)


def same_user(writer):
    _, user, _ = struct.unpack(
        "3i", writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )
    return user == os.getuid()


class Store:
    """The service event loop owns this connection. A claimed job is never retried blindly."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          PRAGMA secure_delete=ON;
          CREATE TABLE IF NOT EXISTS jobs (
            id TEXT, target TEXT, status TEXT, data TEXT, created REAL, error TEXT,
            PRIMARY KEY (id, target));
          CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
          UPDATE jobs SET status='unknown', data=NULL WHERE status='running';
        """)
        self.ready = asyncio.Event()
        self.ready.set()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, json.dumps(value)))

    def submit(self, e, targets):
        validate(e)
        data = json.dumps(e)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            total = self.db.execute("SELECT COUNT(*) FROM jobs WHERE status='pending'").fetchone()[0]
            for target in targets:
                total += self.db.execute(
                    "INSERT OR IGNORE INTO jobs VALUES (?,?,'pending',?,?,NULL)",
                    (e["id"], target, data, time.time()),
                ).rowcount
            if total > 4096:
                raise OverflowError("queue full")
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        self.ready.set()

    def status(self):
        return dict(self.db.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status"))

    async def pump(self, handle):
        import logging

        while True:
            await self.ready.wait()
            row = self.db.execute(
                "SELECT * FROM jobs WHERE status='pending' ORDER BY rowid LIMIT 1"
            ).fetchone()
            if not row:
                self.ready.clear()
                self.db.execute(
                    "DELETE FROM jobs WHERE created<? AND status!='pending'", (time.time() - 604800,)
                )
                continue
            key = (row["id"], row["target"])
            self.db.execute("UPDATE jobs SET status='running' WHERE id=? AND target=?", key)
            state, err = "done", None
            try:
                if time.time() - row["created"] > 86400:
                    raise ValueError("expired")
                await handle(row["target"], json.loads(row["data"]))
            except Exception as exc:
                state = (
                    "unknown"
                    if isinstance(exc, (TimeoutError, ConnectionError, asyncio.IncompleteReadError))
                    else "failed"
                )
                err = type(exc).__name__
                logging.warning("delivery %s to %s: %s", key[0], key[1], err)
            self.db.execute(
                "UPDATE jobs SET status=?,error=?,data=NULL WHERE id=? AND target=?", (state, err, *key)
            )
            await asyncio.sleep(0)


@web.middleware
async def errors(request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        raise web.HTTPBadRequest(text="Invalid or unsupported request") from None
    except OverflowError:
        raise web.HTTPTooManyRequests() from None
    except (TimeoutError, ConnectionError):
        raise web.HTTPServiceUnavailable() from None
