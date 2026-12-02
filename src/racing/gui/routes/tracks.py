"""A track's real outline for the map, from the player's fastest clean lap there."""

from __future__ import annotations

from aiohttp import web

from racing.app.harness.repositories.track_outline import track_outline
from racing.gui.access import viewer_allowed
from racing.gui.context import GUI, json_error

routes = web.RouteTableDef()


@routes.get("/api/tracks/outline")
@viewer_allowed
async def get_outline(request: web.Request) -> web.Response:
    game_id, track = request.query.get("game_id", ""), request.query.get("track", "")
    if not game_id or not track:
        raise json_error(400, "game_id and track are required")
    outline = await request.app[GUI].db.run(lambda conn: track_outline(conn, game_id, track))
    if outline is None:
        raise json_error(404, "No clean lap with positions at this track yet")
    return web.json_response(outline)
