"""The track outline endpoint."""

from __future__ import annotations

import asyncio

from aiohttp.test_utils import TestClient, TestServer

from racing.gui.app import create_app


def test_outline_needs_a_track_and_says_when_there_is_none(settings) -> None:
    async def main() -> None:
        async with TestClient(TestServer(create_app(settings))) as client:
            assert (await client.get("/api/tracks/outline?game_id=f1")).status == 400
            resp = await client.get("/api/tracks/outline", params={"game_id": "f1_25", "track": "Monza"})
            assert resp.status == 404  # the synthetic race's laps are a few points each, not a whole lap
            assert "clean lap" in (await resp.json())["error"]

    asyncio.run(main())
