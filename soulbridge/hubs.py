"""Optional slskd SignalR JSON subscriptions. REST snapshots remain authoritative on reconnect."""

import asyncio
import json

import aiohttp


async def listen(host, hub):
    delay = 1
    url = host.cfg["url"].rstrip("/") + "/hub/" + hub
    headers = {"X-API-Key": host.key}
    while True:
        try:
            async with host.session.ws_connect(
                url, headers=headers, max_msg_size=8 * 1024 * 1024, heartbeat=15
            ) as socket:
                await socket.send_str('{"protocol":"json","version":1}\x1e')
                buffer = ""
                handshake = False
                async for packet in socket:
                    if packet.type != aiohttp.WSMsgType.TEXT:
                        break
                    buffer += packet.data
                    if len(buffer) > 8388608:
                        raise ValueError()
                    *frames, buffer = buffer.split("\x1e")
                    for frame in frames:
                        msg = json.loads(frame)
                        if not handshake:
                            if msg:
                                raise ConnectionError()
                            handshake = True
                            host.hubs.add(hub)
                            host.errors.pop(hub, None)
                            delay = 1
                        elif msg["type"] == 6:
                            await socket.send_str('{"type":6}\x1e')
                        elif msg["type"] == 7:
                            raise ConnectionError()
                        elif msg["type"] == 1:
                            await host.hub_update(hub, msg["target"], msg["arguments"][0])
        except (
            aiohttp.ClientError,
            TimeoutError,
            ConnectionError,
            ValueError,
            KeyError,
            IndexError,
        ) as exc:
            host.errors[hub] = type(exc).__name__
        finally:
            host.hubs.discard(hub)
        await asyncio.sleep(delay)
        delay = min(30, delay * 2)
