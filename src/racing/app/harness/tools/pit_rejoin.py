"""get_pit_rejoin_estimate tool."""

from __future__ import annotations

from typing import Any, Mapping

from racing.app.harness.records import ToolResult
from racing.app.harness.services.pit_rejoin import PitRejoinService
from racing.app.harness.tools.base import Tool


class PitRejoinTool(Tool):
    name = "get_pit_rejoin_estimate"
    description = (
        "Estimate the position the player would rejoin in if they pitted now, with the car just ahead and "
        "behind and the gaps to them. Includes pending penalties (time penalties served at the stop, "
        "drive-throughs, stop-and-gos). Pass stationary_s to set the time in the pit box (e.g. longer when "
        "the driver wants to refuel); otherwise the last stop or a typical tyre change is used. The result "
        "says where each figure came from, so say how sure the estimate is."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "stationary_s": {
                "type": "number",
                "minimum": 0,
                "maximum": 600,
                "description": "Seconds stood in the pit box (tyres, refuelling, repairs).",
            },
        },
        "additionalProperties": False,
    }
    required_fields = ("standings.entries",)

    def __init__(self, service: PitRejoinService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        stationary = args.get("stationary_s")
        if stationary is not None and (isinstance(stationary, bool) or not isinstance(stationary, (int, float))
                                       or not 0 <= stationary <= 600):
            raise ValueError("stationary_s must be a number of seconds from 0 to 600")
        return self._service.estimate(stationary_s=float(stationary) if stationary is not None else None)
