"""get_tyre_status tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.tyres import TyreService
from racing.app.harness.tools.base import Tool


class TyreStatusTool(Tool):
    """Returns current tyre compound, temperatures, wear trend, and estimated laps to cliff."""

    name = "get_tyre_status"
    description = (
        "Get current tyre compound, stint age, corner temperatures/pressures/wear, "
        "wear rate per lap, and estimated laps remaining before the wear cliff."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    required_fields = ("tyres.compound",)

    def __init__(self, service: TyreService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        return self._service.get_tyre_status()
