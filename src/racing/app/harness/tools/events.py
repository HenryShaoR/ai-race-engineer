"""get_recent_events tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from racing.app.harness.records import ToolResult
from racing.app.harness.services.events import EventQueryService
from racing.app.harness.tools.base import Tool


class RecentEventsTool(Tool):
    """Queries recorded race events regardless of active subscriptions or expiry."""

    name = "get_recent_events"
    description = (
        "Query recent recorded race events (flags, safety cars, penalties, fuel alerts, flashbacks) "
        "regardless of current subscriptions, optionally filtered by event types or minimum lap."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "n": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "default": 10,
                "description": "Maximum number of recent events to return.",
            },
            "types": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of canonical event types to filter by.",
            },
            "since_lap": {
                "type": "integer",
                "minimum": 0,
                "description": "Optional minimum lap number filter.",
            },
        },
        "additionalProperties": False,
    }
    required_fields = ()

    def __init__(self, service: EventQueryService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        n = args.get("n", 10)
        types = args.get("types")
        since_lap = args.get("since_lap")
        if isinstance(n, bool) or not isinstance(n, int):
            raise ValueError("n must be an integer")
        if types is not None:
            if not isinstance(types, list) or not all(isinstance(item, str) for item in types):
                raise ValueError("types must be a list of strings")
        if since_lap is not None and (isinstance(since_lap, bool) or not isinstance(since_lap, int)):
            raise ValueError("since_lap must be an integer")
        return self._service.get_recent_events(n=n, types=types, since_lap=since_lap)
