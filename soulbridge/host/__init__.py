"""Install this directory as soulbridge_host. No service dependencies in the desktop process."""

import json
import os
import queue
import select
import socket
import struct
import threading
import time
import uuid
from pathlib import Path

from pynicotine import __version__
from pynicotine.events import events
from pynicotine.pluginsystem import BasePlugin
from pynicotine.slskmessages import UserStatus
from pynicotine.transfers import TransferStatus


def encode_file(data):
    code, name, size, ext, attrs, *_ = data
    return dict(
        filename=name,
        size=size,
        code=code,
        extension=ext,
        isLocked=False,
        bitRate=attrs.get(0),
        length=attrs.get(1),
        isVariableBitRate=bool(attrs[2]) if 2 in attrs else None,
        sampleRate=attrs.get(4),
        bitDepth=attrs.get(5),
    )


def exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        b = sock.recv(size - len(buf))
        if not b:
            raise EOFError()
        buf.extend(b)
    return bytes(buf)


def transmit(sock, msg):
    data = json.dumps(msg, allow_nan=False).encode()
    if len(data) > 8388608:
        raise ValueError("frame too large")
    sock.sendall(struct.pack("!I", len(data)) + data)


class Plugin(BasePlugin):
    def __init__(self):
        self.settings = {
            "socket": str(
                Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")) / "soulbridge" / "host.sock"
            )
        }
        self.metasettings = {"socket": {"description": "Private service socket", "type": "string"}}
        self.pending = queue.Queue(1024)
        self.stop = threading.Event()
        self.session = str(uuid.uuid4())
        self.generation = None
        self.searching = None
        self.tokens = set()
        self.browsing = {}
        self.sequence = 0
        self.managed = {}
        self.sent = None
        self.dropped = 0
        self.stats = {}
        self.inflight = {}

    def init(self):
        if __version__ != "3.3.11":
            raise RuntimeError("Soulbridge requires Nicotine+ 3.3.11")
        self.callbacks = {
            "add-search": self.add_search,
            "file-search-response": self.result,
            "shared-file-list-response": self.shares,
            "message-user": self.private,
            "update-download": self.progress,
            "abort-download": self.progress,
            "clear-download": self.cleared,
            "update-upload": self.upload_progress,
            "clear-upload": self.upload_progress,
        }
        for name, cb in self.callbacks.items():
            events.connect(name, cb)
        self.path_socket = os.path.expanduser(self.settings["socket"])
        self.thread = threading.Thread(target=self.transport, name="Soulbridge", daemon=True)
        self.thread.start()

    def disable(self):
        self.stop.set()
        self.generation = None
        for name, cb in self.callbacks.items():
            events.disconnect(name, cb)
        for token in list(self.tokens):
            self.close_search(token)
        self.browsing.clear()

    def push(self, msg):
        if self.stop.is_set():
            return
        if msg.get("kind") == "progress" and self.pending.qsize() > 768:
            return
        try:
            self.pending.put_nowait(msg)
        except queue.Full:
            self.dropped += 1

    def transport(self):
        retry = None
        while not self.stop.is_set():
            try:
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(3)
                    path = Path(self.path_socket)
                    if len(os.fsencode(path)) >= 108:
                        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
                        try:
                            sock.connect(f"/proc/self/fd/{fd}/{path.name}")
                        finally:
                            os.close(fd)
                    else:
                        sock.connect(str(path))
                    if (
                        struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
                        != os.getuid()
                    ):
                        raise PermissionError()
                    generation = str(uuid.uuid4())
                    self.generation = generation
                    transmit(
                        sock,
                        dict(protocol=1, session=self.session, generation=generation, version=__version__),
                    )
                    while not self.stop.is_set():
                        if retry is None:
                            try:
                                retry = self.pending.get_nowait()
                            except queue.Empty:
                                pass
                        if retry is not None:
                            try:
                                transmit(sock, retry)
                            except (ValueError, TypeError):
                                self.dropped += 1
                            retry = None
                        if select.select([sock], [], [], 0 if not self.pending.empty() else 0.02)[0]:
                            (size,) = struct.unpack("!I", exact(sock, 4))
                            if size > 8388608:
                                raise ValueError()
                            obj = json.loads(exact(sock, size))
                            events.invoke_main_thread(self.request, generation, obj)
            except (OSError, EOFError, ValueError):
                self.generation = None
                self.stop.wait(0.5)

    def request(self, generation, obj):
        if self.stop.is_set() or self.generation != generation:
            return
        try:
            if time.monotonic() > obj["deadline"]:
                raise TimeoutError()
            reply = self.perform(obj["op"], obj["params"])
            self.push(dict(reply=obj["id"], result=reply))
        except Exception as exc:
            self.push(dict(reply=obj["id"], error=type(exc).__name__))

    def perform(self, op, p):
        core = self.core
        user = p.get("user")
        if op == "state":
            return dict(
                username=core.users.login_username,
                online=core.users.login_status != UserStatus.OFFLINE,
                dropped=self.dropped,
                session=self.session,
            )
        if op == "stop_search":
            self.close_search(p["token"])
            return True
        if op == "reconcile":
            return self.reconcile(p)
        if op == "cancel":
            transfer = self.managed.get(p["id"])
            if (
                transfer is None
                or core.downloads.transfers.get(transfer.username + transfer.virtual_path) is not transfer
            ):
                return False
            core.downloads.abort_downloads([transfer], status=TransferStatus.CANCELLED)
            return transfer.status == TransferStatus.CANCELLED
        if core.users.login_status == UserStatus.OFFLINE:
            raise ConnectionError()
        if user and (
            core.network_filter.is_user_ignored(user) or core.network_filter.is_user_ip_ignored(user)
        ):
            raise PermissionError()
        if op == "search":
            self.searching = []
            try:
                core.search.do_search(p["text"], "global", switch_page=False)
                if len(self.searching) != 1:
                    raise ValueError("search token ambiguous")
                token = self.searching[0]
                self.tokens.add(token)
                return token
            finally:
                self.searching = None
        if op == "browse":
            if self.browsing.get(user, 0) < time.monotonic():
                self.browsing[user] = time.monotonic() + 20
                core.userbrowse.request_user_shares(user)
            return True
        if op == "enqueue":
            path = p["filename"]
            if user + path in core.downloads.transfers:
                return False
            root = Path(p["root"]).resolve()
            folder = (root / p["destination"]).resolve()
            if not folder.is_relative_to(root):
                raise ValueError()
            if (folder / path.split("\\")[-1]).exists():
                return False
            core.downloads.enqueue_download(user, path, folder_path=str(folder), size=p["size"])
            transfer = core.downloads.transfers.get(user + path)
            if not transfer or transfer.status in (TransferStatus.FILTERED, TransferStatus.FINISHED):
                return False
            self.managed[p["id"]] = transfer
            return self.snapshot(transfer)
        if op == "send":
            self.sent = None
            if user:
                core.privatechat.send_message(user, p["text"])
            else:
                core.chatrooms.send_message(p["room"], p["text"])
            return self.sent == (user or p.get("room"))
        raise ValueError("unknown operation")

    def reconcile(self, p):
        transfer = self.core.downloads.transfers.get(p["user"] + p["filename"])
        if (
            transfer
            and transfer.username == p["user"]
            and transfer.virtual_path == p["filename"]
            and transfer.size == p["size"]
            and transfer.folder_path == p["folder"]
        ):
            # Never acquire cancellation rights over a transfer merely by matching a path.
            return self.snapshot(transfer)
        return None

    def close_search(self, token):
        if token in self.tokens:
            self.tokens.remove(token)
            self.core.search.remove_search(token)

    def add_search(self, token, search, *args, **kwargs):
        if self.searching is not None:
            self.searching.append(token)

    def result(self, msg):
        if msg.token in self.tokens and msg.list is not None:
            try:
                response = dict(
                    username=msg.username,
                    hasFreeUploadSlot=bool(msg.freeulslots),
                    uploadSpeed=msg.ulspeed,
                    queueLength=msg.inqueue,
                    files=[encode_file(f) for f in msg.list[:10000]],
                )
                self.push(dict(kind="result", token=msg.token, response=response))
            except (ValueError, TypeError, AttributeError):
                self.dropped += 1

    def shares(self, msg):
        if self.browsing.pop(msg.username, 0) < time.monotonic() or msg.list is None:
            return
        if self.core.network_filter.is_user_ignored(
            msg.username
        ) or self.core.network_filter.is_user_ip_ignored(msg.username):
            self.push(dict(kind="browse", user=msg.username, folders=None))
            return
        limit = 20000
        result = {}
        for folder, files in msg.list:
            limit -= 1 + len(files)
            if limit < 0:
                self.push(dict(kind="browse", user=msg.username, folders=None))
                return
            result[folder] = [encode_file(f) for f in files]
        self.push(dict(kind="browse", user=msg.username, folders=result))

    def notice(self, kind, **data):
        self.sequence += 1
        self.push(dict(kind=kind, eid=str(uuid.uuid4()), time=time.time(), sequence=self.sequence, **data))

    def private(self, msg, **kwargs):
        if msg.user and msg.message_id is not None and msg.user != self.core.users.login_username:
            self.notice(
                "private",
                user=msg.user,
                text=msg.message,
                message_id=msg.message_id,
                timestamp=msg.timestamp,
                replayed=not msg.is_new_message,
            )

    def incoming_public_chat_notification(self, room, user, line):
        if user != self.core.users.login_username:
            self.notice("room", room=room, user=user, text=line)

    def outgoing_private_chat_notification(self, user, line):
        self.sent = user

    def outgoing_public_chat_notification(self, room, line):
        self.sent = room

    def server_connect_notification(self):
        self.notice("connected")

    def server_disconnect_notification(self, userchoice):
        self.notice("disconnected", manual=userchoice)
        self.tokens.clear()
        self.browsing.clear()

    @staticmethod
    def snapshot(t):
        return dict(
            user=t.username,
            filename=t.virtual_path,
            folder=t.folder_path,
            size=t.size,
            status=t.status,
            position=t.queue_position,
            offset=t.current_byte_offset or 0,
            speed=t.avg_speed,
        )

    def update(self, t, direction):
        key = (direction, t.username, t.virtual_path)
        previous = self.stats.get(key, {})
        self.stats[key] = self.snapshot(t)
        if previous.get("status") == t.status and time.monotonic() - self.inflight.get(key, 0) < 1:
            return
        self.inflight[key] = time.monotonic()
        self.push(dict(kind="progress", direction=direction, **self.stats[key]))

    def upload_progress(self, transfer, *args, **kwargs):
        self.update(transfer, "Upload")

    def progress(self, transfer, *args, **kwargs):
        self.update(transfer, "Download")

    def cleared(self, transfer, *args, **kwargs):
        self.progress(transfer)
        if transfer.status != TransferStatus.FINISHED:
            self.stats.pop(("Download", transfer.username, transfer.virtual_path), None)
            self.inflight.pop(("Download", transfer.username, transfer.virtual_path), None)
            self.push(dict(kind="removed", user=transfer.username, filename=transfer.virtual_path))
        self.managed = {k: v for k, v in self.managed.items() if v is not transfer}

    def finish(self, direction, user, virtual, real):
        info = self.stats.pop((direction, user, virtual), {})
        if direction == "Download":
            self.managed = {
                k: v for k, v in self.managed.items() if (v.username, v.virtual_path) != (user, virtual)
            }
        self.inflight.pop((direction, user, virtual), None)
        directory = virtual.rpartition("\\")[0]
        pending = False
        if direction == "Download":
            for table in (
                self.core.downloads.queued_users,
                self.core.downloads.active_users,
                self.core.downloads.failed_users,
            ):
                if any(
                    t.virtual_path != virtual
                    and t.virtual_path.rpartition("\\")[0] == directory
                    and t.folder_path == info.get("folder")
                    for t in table.get(user, {}).values()
                ):
                    pending = True
                    break
        self.notice(
            "finished",
            direction=direction,
            user=user,
            filename=virtual,
            real=real,
            info=info,
            pending=pending,
        )

    def download_finished_notification(self, user, virtual_path, real_path):
        self.finish("Download", user, virtual_path, real_path)

    def upload_finished_notification(self, user, virtual_path, real_path):
        self.finish("Upload", user, virtual_path, real_path)
