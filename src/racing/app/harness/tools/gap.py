"""get_gap_to tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.gap import GapService
from racing.app.harness.tools.base import Tool


class GapTool(Tool):
    """Returns time gap and recent pace comparison to a target car."""

    name = "get_gap_to"
    description = (
        "Get the time gap and last-lap pace comparison to a target car "
        "(e.g. 'ahead', 'behind', 'leader', 'P3', or a driver name)."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "default": "ahead",
                "description": "Target specifier: 'ahead', 'behind', 'leader', 'P<pos>', or driver name.",
            },
            "car_index": {
                "type": "integer",
                "minimum": 0,
                "description": "Optional explicit car index overriding target.",
            },
        },
        "additionalProperties": False,
    }
    required_fields = ("standings.entries",)

    def __init__(self, service: GapService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        target = args.get("target", "ahead")
        car_index = args.get("car_index")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("target must be a non-empty string")
        if car_index is not None and (isinstance(car_index, bool) or not isinstance(car_index, int)):
            raise ValueError("car_index must be an integer")
        return self._service.get_gap_to(target=target, car_index=car_index)
