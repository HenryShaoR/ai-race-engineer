"""HTTP routes (``/api/...``) and the live WebSocket (``/ws``)."""

from __future__ import annotations

from aiohttp import web

from racing.gui.routes import config, live, processes, sessions, status


def add_routes(app: web.Application) -> None:
    for module in (status, processes, sessions, live, config):
        app.add_routes(module.routes)
