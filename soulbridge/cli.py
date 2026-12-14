import argparse
import asyncio
import json
import logging
import os
import shutil
import signal
from pathlib import Path

import yaml

from .common import address, load, read, send
from .plugins import inspect_plugin
from .service import Service, state_path
from .targets import definitions


async def run(args):
    if args.op == "install":
        dest = Path(args.directory).expanduser() / "soulbridge_host"
        shutil.copytree(
            Path(__file__).with_name("host"), dest, ignore=shutil.ignore_patterns("__pycache__")
        )
        print("Installed", dest)
        return
    if args.op == "inspect":
        print(json.dumps(inspect_plugin(args.directory), indent=2))
        return
    if args.op == "import":
        print(yaml.safe_dump({"integrations": definitions(args.path)}))
        return
    cfg = load(args.config)
    if args.op == "serve":
        service = Service(cfg)
        stop = asyncio.Event()
        for signum in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(signum, stop.set)
        try:
            await service.start()
            await stop.wait()
        finally:
            await service.close()
        return
    msg = {k: v for k, v in vars(args).items() if k != "config" and v is not None}
    if args.op == "command":
        cmd, _, rest = args.text.lstrip("/").partition(" ")
        msg.update(command=cmd, args=rest)
    with address(state_path(cfg) / "control.sock") as path:
        reader, writer = await asyncio.open_unix_connection(path)
    try:
        await send(writer, msg)
        res = await read(reader)
        if "error" in res:
            raise SystemExit(res["error"])
        print(json.dumps(res["result"], indent=2, ensure_ascii=True))
    finally:
        writer.close()


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="soulbridge")
    parser.add_argument("-c", "--config", default="bridge.yml")
    cmds = parser.add_subparsers(dest="op", required=True)
    cmds.add_parser("serve")
    cmds.add_parser("status")
    cmds.add_parser("install").add_argument(
        "directory", nargs="?", default="~/.local/share/nicotine/plugins"
    )
    cmds.add_parser("inspect").add_argument("directory")
    cmds.add_parser("import").add_argument("path")
    for name in ("disable", "reload"):
        cmds.add_parser(name).add_argument("name")
    for name in ("send", "command"):
        cmd = cmds.add_parser(name)
        cmd.add_argument("text")
        group = cmd.add_mutually_exclusive_group(required=name == "send")
        group.add_argument("--user")
        group.add_argument("--room")
    asyncio.run(run(parser.parse_args()))
