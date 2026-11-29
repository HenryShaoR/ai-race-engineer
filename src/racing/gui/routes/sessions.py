"""Past sessions in the current database."""

from __future__ import annotations

from aiohttp import web

from racing.app.harness.repositories.history import SqliteHistoryRepository
from racing.gui.context import GUI, json_error

routes = web.RouteTableDef()


def _int_query(request: web.Request, name: str, default: int, *, low: int, high: int) -> int:
    try:
        value = int(request.query.get(name, str(default)))
    except ValueError:
        raise json_error(400, f"{name} must be an integer") from None
    return max(low, min(high, value))


@routes.get("/api/sessions")
async def list_sessions(request: web.Request) -> web.Response:
    limit = _int_query(request, "limit", 50, low=1, high=500)
    offset = _int_query(request, "offset", 0, low=0, high=10**9)
    game_id = request.query.get("game_id") or None
    items, total = await request.app[GUI].db.run(
        lambda conn: SqliteHistoryRepository(conn).list_sessions(limit, offset, game_id=game_id)
    )
    return web.json_response({"items": items, "total": total, "limit": limit, "offset": offset})
