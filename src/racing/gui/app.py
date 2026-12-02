"""The aiohttp application: routes, static frontend, access checks, background tasks."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from urllib.parse import urlsplit

from aiohttp import web

from racing.gui.access import AccessPolicy, Role, is_viewer_allowed
from racing.gui.context import GUI, GuiContext, request_role
from racing.gui.dbaccess import DbAccess
from racing.gui.imports import RecordingImport
from racing.gui.live import LiveHub
from racing.gui.meter import MicMeter
from racing.gui.routes import add_routes
from racing.gui.settings import DbProfile, GuiSettings
from racing.gui.supervisor import Supervisor
from racing.gui.tools import PTT_MODULE

logger = logging.getLogger("racing.gui")
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
VITE_DEV_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")

NOT_BUILT_PAGE = """<!doctype html><meta charset="utf-8"><title>AI Race Engineer</title>
<body style="font-family:system-ui;max-width:40rem;margin:4rem auto;line-height:1.5">
<h1>The GUI frontend is not built yet</h1>
<p>Build it once with <code>npm --prefix gui/web ci</code> and <code>npm --prefix gui/web run build</code>,
then reload. For frontend development run <code>npm --prefix gui/web run dev</code> and open
<a href="http://localhost:5173">localhost:5173</a>. The API is up at <a href="/api/status">/api/status</a>.</p>
</body>"""


def _origin_allowed(request: web.Request, settings: GuiSettings) -> bool:
    origin = request.headers.get("Origin")
    if origin is None:
        return True  # not a browser cross-site request (curl, the test client)
    if urlsplit(origin).netloc == request.host:
        return True
    allowed = settings.extra_origins + (VITE_DEV_ORIGINS if settings.dev else ())
    return origin in allowed


def _host_allowed(request: web.Request, settings: GuiSettings) -> bool:
    """The Host header names this PC: an IP address, localhost, or the PC's own name.

    A DNS-rebinding page reaches 127.0.0.1 under its own domain, which the browser puts in Host
    (and in Origin, so the origin check alone would pass it as the host)."""
    hostname = (urlsplit(f"//{request.host}").hostname or "").lower()
    if hostname == "localhost" or hostname in settings.host_names:
        return True
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


VIEW_ONLY_REFUSAL = "View only: this can only be done on the PC running the AI Race Engineer"


@web.middleware
async def access_middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
    """API and WebSocket calls must come from the GUI's own pages (no cross-site requests), addressed
    to this PC by an IP address or its own name (no DNS rebinding).

    The host (the PC the GUI runs on) may call everything; other devices on the network view:
    only handlers marked ``@viewer_allowed`` (live and past telemetry) answer them.
    """
    gui = request.app[GUI]
    role = request_role(request)
    guarded = request.path.startswith("/api/") or request.path == "/ws"
    if guarded and not _host_allowed(request, gui.settings):
        return web.json_response({"error": "unknown host name refused"}, status=403)
    if guarded and not _origin_allowed(request, gui.settings):
        return web.json_response({"error": "cross-origin request refused"}, status=403)
    if guarded and role is Role.VIEWER and not is_viewer_allowed(request.match_info.handler):
        return web.json_response({"error": VIEW_ONLY_REFUSAL}, status=403)
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception:
        if not request.path.startswith("/api/"):
            raise
        logger.exception("Unhandled error in %s %s", request.method, request.path)
        return web.json_response({"error": "internal error (see the GUI log)"}, status=500)


def _add_static(app: web.Application, settings: GuiSettings) -> None:
    index = settings.static_dir / "index.html"
    assets = settings.static_dir / "assets"
    if assets.is_dir():
        app.router.add_static("/assets", assets)

    async def spa(request: web.Request) -> web.StreamResponse:
        if request.path.startswith("/api/"):
            raise web.HTTPNotFound()
        if not index.is_file():
            return web.Response(text=NOT_BUILT_PAGE, content_type="text/html")
        candidate = (settings.static_dir / request.match_info["tail"]).resolve()
        if candidate.is_file() and candidate.is_relative_to(settings.static_dir.resolve()):
            return web.FileResponse(candidate)
        return web.FileResponse(index)  # client-side routes

    app.router.add_get("/{tail:.*}", spa)


async def autostart(gui: GuiContext) -> None:
    """Start the sampler on the live game, then the engineer, as their Start buttons would.

    Skipped when config.yaml does not load (both would refuse to start); a process that fails to
    start is logged and left for the Processes page, it does not stop the GUI."""
    if gui.settings.config_error:
        logger.warning("Not starting the sampler and engineer: config.yaml does not load")
        return
    gui.db.switch(DbProfile.LIVE)
    starts = (
        ("sampler", gui.supervisor.sampler_argv(gui.db.path),
         {"db_profile": DbProfile.LIVE, "mode": DbProfile.LIVE, "replay": None, "speed": 1.0}),
        ("agent", gui.supervisor.agent_argv(gui.db.path), {"db_profile": DbProfile.LIVE, "fake": False}),
    )
    for name, argv, meta in starts:
        try:
            await gui.supervisor.get(name).start(argv, **meta)
            logger.info("Started the %s", "engineer" if name == "agent" else name)
        except Exception:
            logger.exception("Could not start the %s", name)


async def _background(app: web.Application) -> AsyncIterator[None]:
    gui = app[GUI]
    gui.hub.add_tick_callback(gui.supervisor.flush_logs)
    task = asyncio.create_task(gui.hub.run(), name="live-hub")
    if gui.settings.autostart:
        await autostart(gui)
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await gui.meter.stop()
    await gui.importer.stop()
    await gui.supervisor.shutdown()
    gui.db.close()


def create_app(
    settings: GuiSettings, *, supervisor_options: dict | None = None, access: AccessPolicy | None = None
) -> web.Application:
    """The GUI app; ``access`` decides each request's role (default: this PC hosts, others view)."""
    app = web.Application(middlewares=[access_middleware])
    db = DbAccess(settings)
    hub = LiveHub(db)
    supervisor = Supervisor(python_exe=settings.python_exe, cwd=settings.workdir, publish=hub.publish,
                            **(supervisor_options or {}))
    meter = MicMeter([settings.python_exe, "-m", PTT_MODULE, "meter", "--json"], cwd=settings.workdir)
    importer = RecordingImport(python_exe=settings.python_exe, cwd=settings.workdir)
    app[GUI] = GuiContext(settings=settings, db=db, hub=hub, supervisor=supervisor, meter=meter, importer=importer,
                          access=access or AccessPolicy())
    add_routes(app)
    _add_static(app, settings)
    app.cleanup_ctx.append(_background)
    return app
