"""get_leaderboard tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.gap import GapService
from racing.app.harness.tools.base import Tool


class LeaderboardTool(Tool):
    """Returns top standings and cars around the player."""

    name = "get_leaderboard"
    description = (
        "Get the current race classification including the top cars and cars around the player, "
        "with gaps, last/best lap times, tyre compounds, and pit status."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "top_n": {
                "type": "integer",
                "minimum": 1,
                "maximum": 30,
                "default": 10,
                "description": "Number of leading positions to include.",
            },
            "around_player": {
                "type": "integer",
                "minimum": 0,
                "maximum": 10,
                "default": 2,
                "description": "Number of positions ahead and behind the player to include.",
            },
        },
        "additionalProperties": False,
    }
    required_fields = ("standings.entries",)

    def __init__(self, service: GapService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        top_n = args.get("top_n", 10)
        around_player = args.get("around_player", 2)
        if isinstance(top_n, bool) or not isinstance(top_n, int):
            raise ValueError("top_n must be an integer")
        if isinstance(around_player, bool) or not isinstance(around_player, int):
            raise ValueError("around_player must be an integer")
        return self._service.get_leaderboard(top_n=top_n, around_player=around_player)
