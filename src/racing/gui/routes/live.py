"""The live snapshot and the ``/ws`` stream.

Client -> server: ``{"t": "sub", "topics": [...]}`` (topics: state, events, turns, proc, agent,
log:sampler, log:agent). Server -> client: ``hello`` (the snapshot and process states) after
each subscription, then the hub's messages (see ``racing.gui.live``) for those topics.
"""

from __future__ import annotations

import asyncio
import json
import logging

from aiohttp import WSMsgType, web

from racing.app.harness.repositories.sqlite import SqliteRaceRepository
from racing.app.harness.services.gap import GapService
from racing.app.harness.services.pit_rejoin import PitRejoinService
from racing.gui.access import Role, viewer_allowed
from racing.gui.context import GUI, GuiContext, json_error, request_role
from racing.gui.live import LiveClient, snapshot

logger = logging.getLogger("racing.gui.ws")
routes = web.RouteTableDef()
TOPICS = frozenset({"state", "events", "turns", "proc", "agent", "log:sampler", "log:agent"})
VIEWER_TOPICS = frozenset({"state", "events"})  # telemetry only: no radio, agent, processes or logs


# What a viewer's hello leaves empty: the radio, the engineer's state and the processes are not telemetry.
_HOST_ONLY_HELLO: dict = {"processes": [], "turns": [], "agent_status": None, "decisions": []}


async def _hello(gui: GuiContext, role: Role) -> dict:
    hello: dict = {
        "t": "hello",
        "db_profile": gui.db.profile,
        "processes": [proc.info() for proc in gui.supervisor.procs.values()],
        **await gui.db.run(snapshot),
    }
    return hello if role.is_host else {**hello, **_HOST_ONLY_HELLO}


@routes.get("/api/live/snapshot")
@viewer_allowed
async def get_snapshot(request: web.Request) -> web.Response:
    return web.json_response(await _hello(request.app[GUI], request_role(request)))


def _pit_estimate(conn, stationary_s: float | None) -> dict:
    repo = SqliteRaceRepository(conn)
    result = PitRejoinService(repo, gap_service=GapService(repo)).estimate(stationary_s=stationary_s)
    return result.to_dict()


@routes.get("/api/live/pit-estimate")
@viewer_allowed
async def get_pit_estimate(request: web.Request) -> web.Response:
    """Where the player would rejoin if they pitted now (the engineer's get_pit_rejoin_estimate)."""
    raw = request.query.get("stationary_s")
    try:
        stationary = float(raw) if raw else None
    except ValueError:
        raise json_error(400, "stationary_s must be a number of seconds") from None
    if stationary is not None and not 0 <= stationary <= 600:
        raise json_error(400, "stationary_s must be from 0 to 600 seconds")
    return web.json_response(await request.app[GUI].db.run(lambda conn: _pit_estimate(conn, stationary)))


async def _send_loop(ws: web.WebSocketResponse, client: LiveClient) -> None:
    while not ws.closed:
        for msg in await client.next_batch():
            await ws.send_str(json.dumps(msg, separators=(",", ":")))


@routes.get("/ws")
@viewer_allowed
async def websocket(request: web.Request) -> web.WebSocketResponse:
    gui = request.app[GUI]
    role = request_role(request)
    allowed = TOPICS if role.is_host else VIEWER_TOPICS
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
                client.topics = {t for t in data.get("topics", []) if t in allowed}
                client.send_first(await _hello(gui, role))
    finally:
        gui.hub.clients.discard(client)
        sender.cancel()
    return ws
