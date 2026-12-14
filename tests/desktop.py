"""Isolated upstream Nicotine+ with synthetic peers and no network component."""

import builtins
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.environ["NICOTINE_SITE"])
builtins._ = lambda v: v
from pynicotine import config, core
from pynicotine.events import events
from pynicotine.slskmessages import (
    FileSearch,
    FileSearchResponse,
    QueueUpload,
    SharedFileListRequest,
    SharedFileListResponse,
    UserStatus,
)

root = Path.cwd()
config.set_config_file(str(root / "config"))
config.set_data_folder(str(root))
core.init_components(
    {
        "pluginhandler",
        "users",
        "network_filter",
        "buddies",
        "search",
        "privatechat",
        "chatrooms",
        "downloads",
        "statistics",
        "userbrowse",
        "notifications",
    },
    isolated_mode=True,
)
core.shares = SimpleNamespace(initialized=True)
config.sections["plugins"]["soulbridge_host"] = {"socket": sys.argv[1]}
config.sections["plugins"]["enabled"] = ["soulbridge_host"]
config.sections["transfers"]["autoclear_downloads"] = True
config.sections["transfers"]["downloaddir"] = str(root / "manual")
config.sections["searches"]["enable_history"] = False
config.sections["notifications"]["notification_popup_file"] = False
config.sections["notifications"]["notification_popup_folder"] = False
core.users.login_username = "self"
core.users.login_status = UserStatus.ONLINE
core.statistics._start()
core.pluginhandler._start()
assert "soulbridge_host" in core.pluginhandler.enabled_plugins
folder = r"share\Example"
track = "Demo.wav"
payload = (
    b"RIFF"
    + (40).to_bytes(4, "little")
    + b"WAVEfmt "
    + bytes.fromhex("1000000001000100803e0000007d000002001000")
    + b"data"
    + bytes.fromhex("0400000000000000")
)
attrs = {4: 16000, 5: 16}


def network(msg):
    if isinstance(msg, FileSearch):
        response = FileSearchResponse(
            token=msg.token,
            freeulslots=True,
            ulspeed=250000,
            inqueue=0,
            shares=[(1, folder + "\\" + track, len(payload), "wav", attrs)],
        )
        response.username = "peer"
        response.addr = ("127.0.0.1", 1234)
        events.emit_main_thread("file-search-response", response)
    if isinstance(msg, SharedFileListRequest):
        response = SharedFileListResponse()
        response.username = msg.username
        response.list = [(folder, [(1, track, len(payload), "wav", attrs)])]
        events.emit_main_thread("shared-file-list-response", response)
    if isinstance(msg, QueueUpload) and msg.file == folder + "\\" + track:

        def finish():
            transfer = core.downloads.transfers[msg.username + msg.file]
            core.downloads._dequeue_transfer(transfer)
            tmp = root / "partial"
            tmp.write_bytes(payload)
            transfer.file_handle = open(os.fsencode(tmp), "rb")
            core.downloads._finish_transfer(transfer)

        events.invoke_main_thread(finish)


events.connect("queue-network-message", network)
while not (root / "stop").exists():
    events.process_thread_events()
    time.sleep(0.01)
core.pluginhandler.disable_plugin("soulbridge_host")
