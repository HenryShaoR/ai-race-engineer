"""get_fuel_status tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.fuel import FuelService
from racing.app.harness.tools.base import Tool


class FuelTool(Tool):
    """Returns fuel in tank, derived fuel burn per lap, remaining laps, and finish margin."""

    name = "get_fuel_status"
    description = (
        "Get fuel remaining in kg, fuel burn per lap, estimated laps of fuel remaining, "
        "finish fuel margin, whether in-race refueling is allowed, and whether fuel saving "
        "(lift-and-coast / lean mix) or a fuel stop (only if refueling is allowed) is needed to reach the finish. "
        "In timed races the laps remaining are estimated from the clock and recent pace. Where the game has "
        "virtual energy (Le Mans Ultimate), an 'energy' section gives energy left, use per lap, laps of energy "
        "and finish margin, and 'limiting_resource' says whether energy or fuel runs out first."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    required_fields = ("fuel.fuel_in_tank_kg",)

    def __init__(self, service: FuelService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        return self._service.get_fuel_status()
