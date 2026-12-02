"""get_capabilities tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.registry import Tool, ToolRegistry
from racing.app.harness.services.capabilities import CapabilityService


class CapabilitiesTool(Tool):
    """Reports which canonical fields, tools, and event types the current game supports."""

    name = "get_capabilities"
    description = (
        "Inspect which telemetry fields are native, derived, or unavailable in the current game, "
        "along with available tools and supported event types."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    required_fields = ()

    def __init__(self, service: CapabilityService, registry: ToolRegistry) -> None:
        self._service = service
        self._registry = registry

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        caps = self._service.effective_capabilities()
        tool_names = [t.name for t in self._registry.for_session(caps)]
        return self._service.get_capabilities_report(tool_names)
