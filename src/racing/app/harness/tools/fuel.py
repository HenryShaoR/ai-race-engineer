"""get_fuel_status tool."""

from __future__ import annotations

from typing import Any, Mapping

from racing.app.harness.services.fuel import FuelService
from racing.app.harness.tools.base import Tool
from racing.common.canonical import ToolResult


class FuelTool(Tool):
    """Returns fuel in tank, derived fuel burn per lap, remaining laps, and finish margin."""

    name = "get_fuel_status"
    description = (
        "Get fuel remaining in kg, fuel burn per lap, estimated laps of fuel remaining, "
        "finish fuel margin, whether in-race refueling is allowed, and whether fuel saving "
        "(lift-and-coast / lean mix) or a fuel stop (only if refueling is allowed) is needed to reach the finish."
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
