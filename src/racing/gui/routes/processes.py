"""Start, stop and restart the sampler and agent; their logs; the recordings a replay can use."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiohttp import web

from racing.common.recording import read_recording_header
from racing.gui.context import GUI, GuiContext, json_error
from racing.gui.settings import DbProfile
from racing.gui.supervisor import ProcessBusyError

routes = web.RouteTableDef()


def _proc(gui: GuiContext, name: str):
    try:
        return gui.supervisor.get(name)
    except KeyError as exc:
        raise json_error(404, str(exc.args[0])) from None


def resolve_recording(gui: GuiContext, raw: Any) -> Path:
    """A .rec path inside the recordings directory (anything else is refused)."""
    root = gui.settings.recordings_dir.resolve()
    candidate = (root / str(raw or "")).resolve()
    if candidate.suffix != ".rec" or not candidate.is_relative_to(root) or not candidate.is_file():
        raise json_error(400, f"Not a recording in {root}: {raw}")
    return candidate


def _use_profile(gui: GuiContext, profile: DbProfile) -> None:
    """Point the GUI (and the processes started next) at ``profile``'s database."""
    other = gui.supervisor.get("agent")
    if other.running and other.meta.get("db_profile") != profile:
        raise json_error(409, f"The agent is running on the {other.meta.get('db_profile')} database; stop it first")
    gui.db.switch(profile)


@routes.post("/api/processes/sampler/start")
async def start_sampler(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    body = await request.json() if request.can_read_body else {}
    try:
        mode = DbProfile(str(body.get("mode", DbProfile.LIVE)))
    except ValueError:
        raise json_error(400, "mode must be live or replay") from None
    replay = resolve_recording(gui, body.get("replay_path")) if mode is DbProfile.REPLAY else None
    try:
        speed = float(body.get("speed", 1.0))
    except (TypeError, ValueError):
        raise json_error(400, "speed must be a number") from None
    if speed < 0:
        raise json_error(400, "speed must be >= 0")
    if mode is DbProfile.REPLAY and gui.importer.running:
        raise json_error(409, f"Wait for the import of {gui.importer.recording} to finish: it writes the replay database")
    _use_profile(gui, mode)
    argv = gui.supervisor.sampler_argv(gui.db.path, replay=replay, speed=speed)
    meta = {"db_profile": mode, "mode": mode, "replay": replay.name if replay else None, "speed": speed}
    return await _start(gui, "sampler", argv, meta)


@routes.post("/api/processes/agent/start")
async def start_agent(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    body = await request.json() if request.can_read_body else {}
    fake = bool(body.get("fake", False))
    sampler = gui.supervisor.get("sampler")
    if sampler.running:
        _use_profile(gui, sampler.meta.get("db_profile", gui.db.profile))
    argv = gui.supervisor.agent_argv(gui.db.path, fake=fake)
    await gui.meter.stop()  # the engineer takes over the microphone (and publishes its own level)
    return await _start(gui, "agent", argv, {"db_profile": gui.db.profile, "fake": fake})


async def _start(gui: GuiContext, name: str, argv: list[str], meta: dict[str, Any]) -> web.Response:
    try:
        await gui.supervisor.get(name).start(argv, **meta)
    except ProcessBusyError as exc:
        raise json_error(409, str(exc)) from None
    return web.json_response(gui.supervisor.get(name).info())


@routes.post("/api/processes/{name}/stop")
async def stop_process(request: web.Request) -> web.Response:
    proc = _proc(request.app[GUI], request.match_info["name"])
    await proc.stop()
    return web.json_response(proc.info())


@routes.post("/api/processes/{name}/restart")
async def restart_process(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    name = request.match_info["name"]
    _proc(gui, name)
    try:
        await gui.supervisor.restart(name)
    except ProcessBusyError as exc:
        raise json_error(409, str(exc)) from None
    return web.json_response(gui.supervisor.get(name).info())


@routes.get("/api/processes/{name}/logs")
async def process_logs(request: web.Request) -> web.Response:
    proc = _proc(request.app[GUI], request.match_info["name"])
    try:
        tail = int(request.query.get("tail", "500"))
    except ValueError:
        raise json_error(400, "tail must be an integer") from None
    return web.json_response({"lines": [line.to_dict() for line in proc.logs.tail(tail)]})


# A session whose start lies this close after a recording's start came from that recording.
_IMPORTED_WINDOW_S = (-5.0, 120.0)


def _imported_session(conn, created_at: float) -> int | None:
    row = conn.execute("SELECT id FROM sessions WHERE started_at BETWEEN ? AND ? ORDER BY id LIMIT 1",
                       (created_at + _IMPORTED_WINDOW_S[0], created_at + _IMPORTED_WINDOW_S[1])).fetchone()
    return int(row[0]) if row is not None else None


@routes.post("/api/recordings/import")
async def import_recording(request: web.Request) -> web.Response:
    """Replay a recording into the replay database as fast as possible, at the time it was recorded."""
    gui = request.app[GUI]
    body = await request.json() if request.can_read_body else {}
    recording = resolve_recording(gui, body.get("replay_path"))
    sampler = gui.supervisor.get("sampler")
    if sampler.running and sampler.meta.get("db_profile") == DbProfile.REPLAY:
        raise json_error(409, "A replay is running into the replay database; stop it first")
    if gui.importer.running:
        raise json_error(409, f"Already importing {gui.importer.recording}")
    try:
        created_at = read_recording_header(recording).created_at
    except (ValueError, EOFError, KeyError, OSError) as exc:
        raise json_error(400, f"Not a readable recording: {exc}") from None
    existing = await gui.db.run(lambda conn: _imported_session(conn, created_at), profile=DbProfile.REPLAY)
    if existing is not None:
        raise json_error(409, f"This recording looks imported already (session {existing}); delete that session first")
    gui.importer.start(recording, gui.settings.db_path(DbProfile.REPLAY))
    return web.json_response(gui.importer.info())


@routes.get("/api/recordings/import")
async def import_status(request: web.Request) -> web.Response:
    return web.json_response(request.app[GUI].importer.info())


@routes.get("/api/recordings")
async def list_recordings(request: web.Request) -> web.Response:
    root = request.app[GUI].settings.recordings_dir
    files = sorted(root.glob("*.rec"), key=lambda p: p.stat().st_mtime, reverse=True) if root.is_dir() else []
    items = [{"path": p.name, "name": p.stem, "size": p.stat().st_size, "mtime": p.stat().st_mtime} for p in files]
    return web.json_response({"dir": str(root), "items": items})
