"""get_lap_times tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.laps import LapService
from racing.app.harness.tools.base import Tool


class LapTimesTool(Tool):
    """Returns completed player lap times, sector breakdowns (when available), and deltas."""

    name = "get_lap_times"
    description = (
        "Get all completed player lap times for the current session (including lap deltas, "
        "personal best, tyre compound, fuel used, start/end position, and sector breakdown "
        "whenever available from the game), optionally limited to the most recent last_n laps."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "last_n": {
                "type": "integer",
                "minimum": 1,
                "description": (
                    "Optional number of most recent completed laps to return. "
                    "Omit to return all completed laps."
                ),
            },
        },
        "additionalProperties": False,
    }
    required_fields = ("own_car.current_lap",)

    def __init__(self, service: LapService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        last_n = args.get("last_n")
        if last_n is not None and (isinstance(last_n, bool) or not isinstance(last_n, int)):
            raise ValueError("last_n must be an integer")
        return self._service.get_lap_times(last_n=last_n)
