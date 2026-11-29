"""The live snapshot and the ``/ws`` stream.

Client -> server: ``{"t": "sub", "topics": [...]}`` (topics: state, events, turns, proc,
log:sampler, log:agent). Server -> client: ``hello`` (the snapshot and process states) after
each subscription, then the hub's messages (see ``racing.gui.live``) for those topics.
"""

from __future__ import annotations

import asyncio
import json
import logging

from aiohttp import WSMsgType, web

from racing.gui.context import GUI, GuiContext
from racing.gui.live import LiveClient, snapshot

logger = logging.getLogger("racing.gui.ws")
routes = web.RouteTableDef()
TOPICS = frozenset({"state", "events", "turns", "proc", "log:sampler", "log:agent"})


async def _hello(gui: GuiContext) -> dict:
    return {
        "t": "hello",
        "db_profile": gui.db.profile,
        "processes": [proc.info() for proc in gui.supervisor.procs.values()],
        **await gui.db.run(snapshot),
    }


@routes.get("/api/live/snapshot")
async def get_snapshot(request: web.Request) -> web.Response:
    return web.json_response(await _hello(request.app[GUI]))


async def _send_loop(ws: web.WebSocketResponse, client: LiveClient) -> None:
    while not ws.closed:
        for msg in await client.next_batch():
            await ws.send_str(json.dumps(msg, separators=(",", ":")))


@routes.get("/ws")
async def websocket(request: web.Request) -> web.WebSocketResponse:
    gui = request.app[GUI]
    ws = web.WebSocketResponse(heartbeat=20.0)
    await ws.prepare(request)
    client = LiveClient()
    gui.hub.clients.add(client)
    sender = asyncio.create_task(_send_loop(ws, client))
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("t") == "sub":
                client.topics = {t for t in data.get("topics", []) if t in TOPICS}
                client.send_first(await _hello(gui))
    finally:
        gui.hub.clients.discard(client)
        sender.cancel()
    return ws
