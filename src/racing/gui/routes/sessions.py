"""Past sessions in the current database."""

from __future__ import annotations

import time

from aiohttp import web

from racing.app.harness import LocalHarness
from racing.app.harness.repositories.history import SqliteHistoryRepository
from racing.common.db import SamplerStatus
from racing.gui.access import viewer_allowed
from racing.gui.context import GUI, json_error, request_role

routes = web.RouteTableDef()


def _int_query(request: web.Request, name: str, default: int, *, low: int, high: int) -> int:
    try:
        value = int(request.query.get(name, str(default)))
    except ValueError:
        raise json_error(400, f"{name} must be an integer") from None
    return max(low, min(high, value))


@routes.get("/api/sessions")
@viewer_allowed
async def list_sessions(request: web.Request) -> web.Response:
    limit = _int_query(request, "limit", 50, low=1, high=500)
    offset = _int_query(request, "offset", 0, low=0, high=10**9)
    game_id = request.query.get("game_id") or None
    items, total = await request.app[GUI].db.run(
        lambda conn: SqliteHistoryRepository(conn).list_sessions(limit, offset, game_id=game_id)
    )
    return web.json_response({"items": items, "total": total, "limit": limit, "offset": offset})


HEARTBEAT_STALE_S = 5.0  # a heartbeat older than this means the sampler is not writing


def _session_id(request: web.Request) -> int:
    try:
        return int(request.match_info["sid"])
    except ValueError:
        raise json_error(400, "session id must be an integer") from None


async def _history(request: web.Request, fn):
    """Run ``fn(repo)`` on the DB thread; 404 when the session does not exist."""
    sid = _session_id(request)

    def work(conn):
        repo = SqliteHistoryRepository(conn)
        return None if repo.session(sid) is None else fn(repo, sid)

    result = await request.app[GUI].db.run(work)
    if result is None:
        raise json_error(404, f"No session {sid}")
    return result


@routes.get("/api/sessions/{sid}")
@viewer_allowed
async def get_session(request: web.Request) -> web.Response:
    return web.json_response(await _history(request, lambda repo, sid: repo.session(sid)))


@routes.get("/api/sessions/{sid}/laps")
@viewer_allowed
async def get_laps(request: web.Request) -> web.Response:
    return web.json_response({"items": await _history(request, lambda repo, sid: repo.laps(sid))})


@routes.get("/api/sessions/{sid}/samples")
@viewer_allowed
async def get_samples(request: web.Request) -> web.Response:
    """?fields=own_car.speed_kph,fuel.fuel_in_tank_kg&max_points=2000&lap=3"""
    names = [n for n in request.query.get("fields", "").split(",") if n]
    if not names:
        raise json_error(400, "fields is required (comma-separated, e.g. own_car.speed_kph)")
    max_points = _int_query(request, "max_points", 2000, low=2, high=20000)
    lap = _int_query(request, "lap", 0, low=0, high=10**6) if "lap" in request.query else None
    try:
        data = await _history(
            request, lambda repo, sid: repo.samples_columns(sid, names, max_points=max_points, lap=lap)
        )
    except ValueError as exc:
        raise json_error(400, str(exc)) from None
    return web.json_response(data)


@routes.get("/api/sessions/{sid}/frames")
@viewer_allowed
async def get_frames(request: web.Request) -> web.Response:
    """Playback frames: ?from=T&to=T (epoch seconds, sample times) and at most ?limit=N of them."""
    try:
        start = float(request.query.get("from", "0"))
        end = float(request.query.get("to", "1e12"))
    except ValueError:
        raise json_error(400, "from and to must be numbers (seconds)") from None
    limit = _int_query(request, "limit", 1000, low=1, high=5000)
    return web.json_response(await _history(request, lambda repo, sid: repo.frames(sid, start, end, limit)))


@routes.get("/api/sessions/{sid}/summary")
@viewer_allowed
async def get_summary(request: web.Request) -> web.Response:
    """The engineer's race summary (get_race_summary) for this session, as it stood at its end."""
    result = await _history(
        request, lambda repo, sid: LocalHarness.for_session(repo.connection, sid).call("get_race_summary").to_dict())
    return web.json_response(result)


@routes.get("/api/sessions/{sid}/traces")
@viewer_allowed
async def get_traces(request: web.Request) -> web.Response:
    """The 10 Hz driving trace: ?lap=3&max_points=5000 (sessions recorded before it existed have none)."""
    max_points = _int_query(request, "max_points", 5000, low=2, high=50000)
    lap = _int_query(request, "lap", 0, low=0, high=10**6) if "lap" in request.query else None
    return web.json_response(await _history(
        request, lambda repo, sid: repo.traces_columns(sid, lap=lap, max_points=max_points)))


@routes.get("/api/sessions/{sid}/conversation")
async def get_conversation(request: web.Request) -> web.Response:
    return web.json_response({"items": await _history(request, lambda repo, sid: repo.conversation(sid))})


@routes.get("/api/sessions/{sid}/timeline")
@viewer_allowed
async def get_timeline(request: web.Request) -> web.Response:
    include_turns = request_role(request).is_host  # the radio is not telemetry: viewers get the events
    items = await _history(request, lambda repo, sid: repo.timeline(sid, include_turns=include_turns))
    return web.json_response({"items": items})


def _is_being_written(repo: SqliteHistoryRepository, sid: int) -> bool:
    session, hb = repo.session(sid), repo.heartbeat()
    latest = repo.latest_session()
    return bool(
        session and session["ended_at"] is None and latest and latest["id"] == sid
        and hb and hb["status"] == SamplerStatus.RUNNING and time.time() - hb["updated_at"] < HEARTBEAT_STALE_S
    )


@routes.delete("/api/sessions/{sid}")
async def delete_session(request: web.Request) -> web.Response:
    def work(repo: SqliteHistoryRepository, sid: int):
        if _is_being_written(repo, sid):
            return "live"
        return repo.delete_session(sid)

    if await _history(request, work) == "live":
        raise json_error(409, "The sampler is still recording this session; stop it first")
    return web.json_response({"deleted": True})
