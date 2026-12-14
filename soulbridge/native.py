import asyncio
import logging
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from .common import VERSION, event, read, same_user, send, uid


def utc(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


class Link:
    def __init__(self):
        self.writer = None
        self.calls = {}
        self.session = None
        self.version = None
        self.consume = None

    async def accept(self, reader, writer):
        try:
            if self.writer or not same_user(writer):
                return
            hello = await asyncio.wait_for(read(reader), 3)
            if hello["protocol"] != VERSION or self.writer:
                return
            self.version = hello["version"]
            self.session = hello["session"]
            self.writer = writer
            await self.consume(dict(kind="online"))
            while True:
                msg = await read(reader)
                if "reply" in msg:
                    waiter = self.calls.get(msg["reply"])
                    if waiter and not waiter.done():
                        if "error" in msg:
                            waiter.set_exception(ConnectionError(msg["error"]))
                        else:
                            waiter.set_result(msg["result"])
                        # Register the token or transfer before the next buffered notification.
                        await asyncio.sleep(0)
                else:
                    try:
                        await self.consume(msg)
                    except Exception as exc:
                        logging.warning("rejected host event: %s", type(exc).__name__)
        except (EOFError, TimeoutError, ValueError, ConnectionError, KeyError):
            pass
        finally:
            writer.close()
            if self.writer is writer:
                self.writer = None
                for waiter in self.calls.values():
                    if not waiter.done():
                        waiter.set_exception(ConnectionError("disconnected"))
                await self.consume(dict(kind="offline"))

    async def call(self, op, **params):
        if not self.writer:
            raise ConnectionError("Nicotine+ disconnected")
        key = uid()
        future = self.calls[key] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(5):
                await send(self.writer, dict(id=key, op=op, params=params, deadline=time.monotonic() + 5))
                return await future
        finally:
            self.calls.pop(key, None)


class NativeEvents:
    def __init__(self, api, targets, store):
        self.api, self.targets, self.store = api, targets, store
        self.progress = {}
        self.failed = set()
        self.background = set()
        self.last_sequence = {}
        self.gaps = 0

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def close(self):
        for task in self.background:
            task.cancel()
        await asyncio.gather(*self.background, return_exceptions=True)

    def emit(self, msg, kind, **data):
        e = event(kind, **data)
        e.update(id=msg["eid"], timestamp=utc(msg["time"]))
        self.targets.submit(self.store, e)

    async def consume(self, m):
        k = m["kind"]
        if "sequence" in m:
            session = self.api.link.session
            expected = self.last_sequence.get(session, m["sequence"] - 1) + 1
            if expected < m["sequence"]:
                self.gaps += m["sequence"] - expected
            self.last_sequence[session] = m["sequence"]
        if k == "online":
            self.spawn(self.api.reconcile())
        elif k == "offline":
            self.api.detach()
        elif k == "result":
            self.api.response(m["token"], m["response"])
        elif k == "browse":
            self.api.folders(m["user"], m["folders"])
        elif k == "connected":
            self.emit(m, "SoulseekClientConnected")
        elif k == "disconnected":
            self.api.detach()
            self.emit(
                m,
                "SoulseekClientDisconnected",
                message="Manual disconnect" if m["manual"] else "Disconnected",
                exception=None,
            )
        elif k in ("room", "private"):
            msg = dict(username=m["user"], message=m["text"], timestamp=utc(m["time"]), direction="In")
            if k == "room":
                msg["roomName"] = m["room"]
                self.emit(m, "RoomMessageReceived", message=msg)
            else:
                msg.update(id=m["message_id"], wasReplayed=m["replayed"], isAcknowledged=True)
                if m["timestamp"]:
                    msg["timestamp"] = utc(m["timestamp"])
                self.emit(m, "PrivateMessageReceived", message=msg)
        elif k == "removed":
            self.api.status(m, removed=True)
            self.failed.add(("Download", m["user"], m["filename"]))
        elif k == "progress":
            key = m["direction"], m["user"], m["filename"]
            self.progress[key] = m
            if key[0] == "Download":
                self.api.status(m)
                if m["status"] in ("Transferring", "Queued"):
                    self.failed.discard(key)
        elif k == "finished":
            await self.finished(m)

    async def finished(self, m):
        direction, user, filename = m["direction"], m["user"], m["filename"]
        key = direction, user, filename
        info = self.progress.pop(key, m["info"])
        real = Path(m["real"])
        try:
            size = (await asyncio.to_thread(real.stat)).st_size
            if not real.is_file() or (info.get("size") and size != info["size"]):
                raise ValueError()
        except (OSError, ValueError):
            self.failed.add(key)
            if direction == "Download":
                self.api.status(m, removed=True)
            return
        transfer = None
        if direction == "Download":
            transfer = self.api.finished(m, size)
        timestamp = utc(m["time"])
        if transfer is None:
            transfer = dict(
                id=str(uuid.uuid5(uuid.UUID(m["eid"]), "transfer")),
                username=user,
                filename=filename,
                direction=direction,
                size=size,
                bytesTransferred=size,
                bytesRemaining=0,
                percentComplete=100,
                endedAt=timestamp,
                state="Completed, Succeeded",
                averageSpeed=info.get("speed"),
            )
        self.emit(
            m,
            direction + "FileComplete",
            localFilename=str(real),
            remoteFilename=filename,
            transfer=transfer,
        )
        if direction != "Download":
            return
        self.failed.discard(key)
        directory = filename.rpartition("\\")[0]

        def sibling(other):
            return other[:2] == key[:2] and other[2].rpartition("\\")[0] == directory

        if (
            not directory
            or not info
            or m.get("pending")
            or any(sibling(other) for other in self.progress.keys() | self.failed)
        ):
            return
        if not self.api.group_ready(user, directory, real.parent):
            return
        self.emit(
            {**m, "eid": str(uuid.uuid5(uuid.UUID(m["eid"]), "directory"))},
            "DownloadDirectoryComplete",
            username=user,
            localDirectoryName=str(real.parent),
            remoteDirectoryName=directory,
        )
