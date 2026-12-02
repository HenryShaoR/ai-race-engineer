"""get_track_map tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.track_map import TrackMapService
from racing.app.harness.tools.base import Tool


class TrackMapTool(Tool):
    """Returns a 1D circular circuit map of traffic, physical neighbors, and hazard zones."""

    name = "get_track_map"
    description = (
        "Get a 1D circular circuit map showing the player's track location (% and sector), "
        "active yellow/hazard marshal zones with distance ahead, the physically closest "
        "on-track car ahead and behind (distinguishing lapped traffic and leaders lapping "
        "the player from direct rivals), and where all cars are around the circuit."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "nearby_only": {
                "type": "boolean",
                "default": False,
                "description": (
                    "If true, return only the player and nearest 3 on-track cars ahead "
                    "and behind instead of the full grid."
                ),
            },
        },
        "additionalProperties": False,
    }
    required_fields = ("standings.entries",)

    def __init__(self, service: TrackMapService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        nearby_only = args.get("nearby_only", False)
        if not isinstance(nearby_only, bool):
            raise ValueError("nearby_only must be a boolean")
        return self._service.get_track_map(nearby_only=nearby_only)
