"""The engineer's tools, run from the GUI: exactly the numbers the engineer sees.

Only the read-only ``get_*`` tools; the ones that change what the engineer is told (subscribe,
unsubscribe, mute_for) are refused. Arguments come from the query string; each value is read as
JSON when it parses (numbers, true/false, lists), else as text.
"""

from __future__ import annotations

import json
from typing import Any

from aiohttp import web

from racing.app.harness import LocalHarness, ToolSchema
from racing.gui.context import GUI, json_error

routes = web.RouteTableDef()


def _read_only(name: str) -> bool:
    return name.startswith("get_")


def _definitions(conn) -> list[dict[str, Any]]:
    harness = LocalHarness.from_db(conn)
    return [d for d in harness.list_tools(ToolSchema.CANONICAL) if _read_only(d["name"])]


def _arg(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


@routes.get("/api/live/tools")
async def list_tools(request: web.Request) -> web.Response:
    return web.json_response({"items": await request.app[GUI].db.run(_definitions)})


@routes.get("/api/live/tool/{name}")
async def run_tool(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if not _read_only(name):
        raise json_error(403, f"'{name}' changes the engineer's state; only the get_* tools can be run here")
    args = {key: _arg(value) for key, value in request.query.items()}
    result = await request.app[GUI].db.run(lambda conn: LocalHarness.from_db(conn).call(name, args))
    return web.json_response(result.to_dict())
