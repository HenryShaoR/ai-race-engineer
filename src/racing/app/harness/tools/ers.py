"""get_ers_status tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.ers import ErsService
from racing.app.harness.tools.base import Tool


class ErsStatusTool(Tool):
    """Returns player ERS battery state, deploy mode, per-lap harvest/deploy, and overtake status."""

    name = "get_ers_status"
    description = (
        "Get player ERS battery state of charge (percentage and MJ), deploy mode, "
        "energy harvested and deployed this lap, remaining lap deploy allowance, "
        "and overtake availability if supported by the game."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    required_fields = ("own_car.ers_store_energy_j",)

    def __init__(self, service: ErsService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        return self._service.get_ers_status()
