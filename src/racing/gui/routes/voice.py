"""Voice setup on the host PC: list audio devices and wheels, bind the push-to-talk key or button.

Binding runs ``racing-ptt bind``, which waits for the press and writes it to config.yaml.
"""

from __future__ import annotations

from aiohttp import web

from racing.gui.context import GUI, GuiContext, json_error
from racing.gui.tools import PTT_MODULE, ToolError, run_json

routes = web.RouteTableDef()
BIND_TIMEOUT_S = 15


def _ptt(gui: GuiContext, *args: str) -> list[str]:
    return [gui.settings.python_exe, "-m", PTT_MODULE, *args]


@routes.get("/api/voice/devices")
async def list_devices(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    try:
        devices = await run_json(_ptt(gui, "devices", "--json"), cwd=gui.settings.workdir, timeout_s=20)
    except ToolError as exc:
        raise json_error(422, f"Could not list devices: {exc}") from None
    return web.json_response(devices)


@routes.get("/api/voice/meter")
async def meter(request: web.Request) -> web.Response:
    """The microphone level while the engineer is stopped (it publishes its own while it runs)."""
    gui = request.app[GUI]
    if gui.supervisor.get("agent").running:
        raise json_error(409, "The engineer is using the microphone; its level is on the Engineer page")
    return web.json_response(await gui.meter.read())


@routes.post("/api/voice/bind")
async def bind(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    body = await request.json() if request.can_read_body else {}
    target = str(body.get("target", ""))
    if target not in ("keyboard", "wheel"):
        raise json_error(400, "target must be keyboard or wheel")
    if gui.supervisor.get("agent").running:
        raise json_error(409, "Stop the engineer first: it is listening to the push-to-talk inputs")
    lock = gui.bind_lock
    if lock.locked():
        raise json_error(409, "Already waiting for a press")
    async with lock:
        argv = _ptt(gui, "bind", "--target", target, "--timeout", str(BIND_TIMEOUT_S), "--json")
        try:
            result = await run_json(argv, cwd=gui.settings.workdir, timeout_s=BIND_TIMEOUT_S + 10)
        except ToolError as exc:
            raise json_error(422, str(exc)) from None
    return web.json_response(result)
