"""Overall status, and switching between the live and replay databases."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from aiohttp import web

from racing.app.harness.repositories.history import SqliteHistoryRepository
from racing.common.games import GAMES, display_name
from racing.gui.access import Role, viewer_allowed
from racing.gui.context import GUI, GuiContext, json_error, request_role

routes = web.RouteTableDef()


def _db_status(conn: sqlite3.Connection) -> dict[str, Any]:
    repo = SqliteHistoryRepository(conn)
    hb = repo.heartbeat()
    if hb is not None:
        hb["age_s"] = round(max(0.0, time.time() - hb["updated_at"]), 3)
    return {"heartbeat": hb, "active_session": repo.latest_session()}


async def status_payload(gui: GuiContext, role: Role = Role.HOST) -> dict[str, Any]:
    """The GUI's state; a viewer gets only what describes the telemetry (no processes, paths or config)."""
    payload: dict[str, Any] = {"role": role.value, "db_profile": gui.db.profile, **await gui.db.run(_db_status)}
    if role.is_host:
        payload.update(
            db_path=str(gui.db.path),
            config_error=gui.settings.config_error,
            processes=[proc.info() for proc in gui.supervisor.procs.values()],
        )
    return payload


@routes.get("/api/status")
@viewer_allowed
async def get_status(request: web.Request) -> web.Response:
    return web.json_response(await status_payload(request.app[GUI], request_role(request)))


@routes.get("/api/games")
@viewer_allowed
async def list_games(request: web.Request) -> web.Response:
    """Every supported game: its id (the config and database value), name and config section."""
    items = [{"id": game_id, "name": display_name(game_id), "config_section": rules.config_section}
             for game_id, rules in GAMES.items()]
    return web.json_response({"items": items})


@routes.post("/api/db/profile")
async def set_profile(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    body = await request.json()
    profile = str(body.get("profile", ""))
    if gui.supervisor.any_running() and profile != gui.db.profile:
        raise json_error(409, "Stop the sampler and agent before switching databases")
    try:
        gui.db.switch(profile)
    except ValueError as exc:
        raise json_error(400, str(exc)) from None
    return web.json_response(await status_payload(gui))
