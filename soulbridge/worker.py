"""One private interpreter per extension. Invoked by the supervisor with python -IS."""

import builtins
import contextlib
import importlib.util
import io
import json
import os
import resource
import struct
import sys
from pathlib import Path
from types import SimpleNamespace as NS

wire = os.fdopen(os.dup(1), "wb", buffering=0)
os.dup2(2, 1)
outbox = []


def reply(value):
    data = json.dumps(value, allow_nan=False).encode()
    wire.write(struct.pack("!I", len(data)) + data)


def action(kind, **payload):
    if len(outbox) >= 32:
        raise OverflowError("action budget")
    outbox.append(dict(kind=kind, **payload))


def chat(key):
    return NS(
        show_user=lambda *a, **kw: None,
        joined_rooms={},
        send_message=lambda name, text: action("send", text=text, **{key: name}),
        echo_message=lambda name, text, *args: action("echo", text=text, **{key: name}),
    )


def check_settings(plugin, settings):
    for k, v in settings.items():
        if k not in plugin.settings:
            raise ValueError(f"unknown setting {k}")
        spec = plugin.metasettings.get(k, {})
        kind = spec.get("type")
        expected = {
            "integer": int,
            "int": int,
            "bool": bool,
            "string": str,
            "float": float,
            "list string": list,
        }.get(kind)
        if expected and type(v) is not expected and not (expected is float and type(v) is int):
            raise ValueError(f"wrong type for {k}")
        if kind == "list string" and any(not isinstance(i, str) for i in v):
            raise ValueError(f"wrong type for {k}")
        if (
            "options" in spec
            and v not in spec["options"]
            or "minimum" in spec
            and v < spec["minimum"]
            or "maximum" in spec
            and v > spec["maximum"]
        ):
            raise ValueError(f"invalid value for {k}")


def main(init):
    for key, limit in [
        (resource.RLIMIT_AS, 512 * 1024**2),
        (resource.RLIMIT_NOFILE, 128),
        (resource.RLIMIT_FSIZE, 128 * 1024**2),
        (resource.RLIMIT_CORE, 0),
    ]:
        previous = resource.getrlimit(key)[1]
        limit = limit if previous == resource.RLIM_INFINITY else min(limit, previous)
        resource.setrlimit(key, (limit, limit))
    sys.path.insert(0, init["site"])
    builtins._ = lambda text: text
    from pynicotine import __version__, core
    from pynicotine.config import config
    from pynicotine.events import events
    from pynicotine.pluginsystem import BasePlugin, PluginHandler
    from pynicotine.slskmessages import UserStatus

    if __version__ != "3.3.11":
        raise RuntimeError("requires Nicotine+ 3.3.11")

    path = Path(init["path"])
    name = init["name"]
    settingsfile = Path.home() / "settings.json"
    config.set_data_folder(str(Path.home() / "nicotine"))
    config.sections["words"]["commands"] = False
    config.sections["plugins"]["enabled"] = []
    config.sections["server"]["login"] = init["user"]
    core.users = NS(login_username=init["user"], login_status=UserStatus.OFFLINE, addresses={})
    core.chatrooms = chat("room")
    core.privatechat = chat("user")
    core.userbrowse = NS(
        request_user_shares=lambda user: action("browse", user=user),
        browse_user=lambda user, **kwargs: action("browse", user=user),
    )

    def search(text, mode="global", **kwargs):
        if mode != "global":
            raise ValueError("only global searches")
        action("search", text=text)

    core.search = NS(do_search=search)
    core.downloads = NS(
        enqueue_download=lambda username, virtual_path, size=0, **kw: action(
            "download", user=username, filename=virtual_path, size=size
        )
    )

    def ignored(user, *args):
        if init.get("ignored") is None:
            raise RuntimeError("missing ignore policy")
        return user in init["ignored"]

    core.network_filter = NS(is_user_ignored=ignored, is_user_ip_ignored=ignored)

    class Handler(PluginHandler):
        failure = None

        def _import_plugin_instance(self, plugin_name):
            try:
                return self.construct()
            except Exception as exc:
                self.failure = exc
                raise

        def construct(self):
            sys.path.insert(0, str(path))
            spec = importlib.util.spec_from_file_location(
                name, path / "__init__.py", submodule_search_locations=[str(path)]
            )
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            BasePlugin.internal_name = name
            BasePlugin.human_name = init["title"]
            BasePlugin.path = str(path)
            inst = mod.Plugin()
            saved = json.loads(settingsfile.read_text()) if settingsfile.exists() else {}
            current = {**saved, **init["settings"]}
            check_settings(inst, current)
            config.sections["plugins"][name.lower()] = current
            self.plugin_settings(name, inst)
            return inst

        def show_plugin_error(self, plugin_name, error):
            self.failure = error

    handler = core.pluginhandler = Handler(isolated_mode=True)
    BasePlugin.parent = handler
    BasePlugin.core = core
    BasePlugin.config = config
    events.enable()
    events._start()
    if not handler.enable_plugin(name):
        raise handler.failure or RuntimeError("load failed")
    plugin = handler.enabled_plugins[name]

    def persist():
        data = json.dumps(plugin.settings, allow_nan=False)
        if not settingsfile.exists() or settingsfile.read_text() != data:
            tmp = settingsfile.with_suffix(".tmp")
            tmp.write_text(data)
            tmp.replace(settingsfile)

    commands = {
        k: [item.strip().lstrip("/") for item in handler.get_command_list(k)] for k in handler.commands
    }
    hooks = [
        key
        for key in dir(BasePlugin)
        if key.endswith(("_event", "_notification"))
        and getattr(type(plugin), key, None) != getattr(BasePlugin, key)
    ]
    persist()
    reply(dict(commands=commands, hooks=hooks, actions=outbox))
    outbox.clear()
    try:
        while True:
            msg = receive()
            if not msg:
                return
            kind = msg["kind"]
            result = None
            handler.failure = None
            try:
                if kind == "stop":
                    if msg.get("shutdown"):
                        handler.shutdown_notification()
                    handler.disable_plugin(name)
                    persist()
                    reply({})
                    return
                if kind == "tick":
                    events.process_thread_events()
                elif kind == "search_started":
                    events.emit(
                        "add-search",
                        msg["token"],
                        NS(term=msg["text"], token=msg["token"], mode="global"),
                        False,
                    )
                elif kind == "search_result":
                    r = msg["response"]
                    files = []
                    for f in r["files"]:
                        attrs = {
                            k: f[n]
                            for k, n in (
                                (0, "bitRate"),
                                (1, "length"),
                                (2, "isVariableBitRate"),
                                (4, "sampleRate"),
                                (5, "bitDepth"),
                            )
                            if f.get(n) is not None
                        }
                        files.append((1, f["filename"], f["size"], "", attrs))
                    events.emit(
                        "file-search-response",
                        NS(
                            username=r["username"],
                            token=r["token"],
                            freeulslots=r["hasFreeUploadSlot"],
                            ulspeed=r["uploadSpeed"],
                            inqueue=r["queueLength"],
                            list=files,
                            privatelist=[],
                        ),
                    )
                elif kind == "command":
                    string = io.StringIO()
                    with contextlib.redirect_stdout(string):
                        result = handler._trigger_command(
                            msg["command"], msg["args"], user=msg.get("user"), room=msg.get("room")
                        )
                    if string.getvalue():
                        action("echo", text=string.getvalue().rstrip())
                elif kind == "snapshot":
                    core.users.login_status = UserStatus.ONLINE if msg["online"] else UserStatus.OFFLINE
                    core.chatrooms.joined_rooms = {room: None for room in msg.get("rooms", [])}
                elif kind == "hook" and msg["hook"] in hooks:
                    rv = getattr(plugin, msg["hook"])(*msg["args"])
                    if isinstance(rv, tuple):
                        result = list(rv)
                    elif rv in (0, 1, 2):
                        result = rv
                if handler.failure:
                    raise handler.failure
                persist()
                reply(dict(result=result, actions=outbox))
            except Exception as exc:
                reply(dict(error=type(exc).__name__))
            outbox.clear()
    finally:
        events._quit()


def receive():
    size = sys.stdin.buffer.read(4)
    if not size:
        return None
    (n,) = struct.unpack("!I", size)
    if n > 8388608:
        raise ValueError()
    return json.loads(sys.stdin.buffer.read(n))


if __name__ == "__main__":
    try:
        main(receive())
    except Exception as exc:
        reply(dict(error=type(exc).__name__, detail=str(exc)[:150]))
        os._exit(1)
