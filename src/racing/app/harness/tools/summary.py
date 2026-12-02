"""get_race_summary tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.summary import RaceSummaryService
from racing.app.harness.tools.base import Tool


class RaceSummaryTool(Tool):
    """Returns a compact summary of the current session, position, tyres, fuel, and events."""

    name = "get_race_summary"
    description = (
        "Get a compact overall race summary including session progress, position and gaps, "
        "tyre status, fuel margin, track conditions, recent events, and active subscriptions."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    required_fields = ("session.session_type",)

    def __init__(self, service: RaceSummaryService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        return self._service.get_race_summary()
