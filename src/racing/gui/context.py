"""What every route handler reaches through ``request.app[GUI]``."""

from __future__ import annotations

import asyncio
import ipaddress
from dataclasses import dataclass, field

from aiohttp import web

from racing.gui.dbaccess import DbAccess
from racing.gui.imports import RecordingImport
from racing.gui.live import LiveHub
from racing.gui.meter import MicMeter
from racing.gui.settings import GuiSettings
from racing.gui.supervisor import Supervisor


@dataclass
class GuiContext:
    settings: GuiSettings
    db: DbAccess
    hub: LiveHub
    supervisor: Supervisor
    meter: MicMeter
    importer: RecordingImport
    # Held while racing-ptt waits for a push-to-talk press (one bind at a time).
    bind_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


GUI = web.AppKey("gui", GuiContext)


def is_local_request(request: web.Request) -> bool:
    """Whether the request comes from the PC the GUI runs on (a loopback address)."""
    try:
        return ipaddress.ip_address(request.remote or "").is_loopback
    except ValueError:
        return False


def json_error(status: int, message: str) -> web.HTTPException:
    """An HTTP error whose body is ``{"error": message}``."""
    classes = {400: web.HTTPBadRequest, 403: web.HTTPForbidden, 404: web.HTTPNotFound, 409: web.HTTPConflict,
               422: web.HTTPUnprocessableEntity}
    return classes[status](text=web.json_response({"error": message}).text, content_type="application/json")
