"""Running the engineer's read-only tools from the GUI."""

from __future__ import annotations

from aiohttp.test_utils import TestClient

from tests.support.gui import run_gui


def test_read_only_tools_run_and_the_rest_are_refused(settings) -> None:
    async def scenario(client: TestClient) -> None:
        names = [t["name"] for t in (await (await client.get("/api/live/tools")).json())["items"]]
        assert "get_race_summary" in names and "get_leaderboard" in names
        assert not {"subscribe", "unsubscribe", "mute_for"} & set(names)
        summary = await (await client.get("/api/live/tool/get_race_summary")).json()
        assert "available" in summary
        board = await (await client.get("/api/live/tool/get_leaderboard", params={"top_n": "2"})).json()
        assert board["available"] and board["data"]["total_cars"] == 3  # the synthetic race
        assert (await client.get("/api/live/tool/subscribe", params={"event_type": "yellow_flag"})).status == 403
        unknown = await (await client.get("/api/live/tool/get_nothing")).json()
        assert unknown["available"] is False and "Unknown tool" in unknown["reason"]

    run_gui(settings, scenario)
