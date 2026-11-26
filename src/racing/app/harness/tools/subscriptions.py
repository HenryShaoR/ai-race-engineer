"""Event subscription management tools: get_event_types, subscribe, unsubscribe, mute_for."""

from __future__ import annotations

from typing import Any, Mapping

from racing.app.harness.services.capabilities import telemetry_health
from racing.app.harness.subscriptions.service import SubscriptionService
from racing.app.harness.tools.base import Tool
from racing.common.canonical import ToolResult


class GetEventTypesTool(Tool):
    """Lists the event catalog with subscription status, mute state, and game support."""

    name = "get_event_types"
    description = (
        "List all canonical event types with their descriptions, whether each is currently subscribed "
        "or muted, whether it is mandatory, and whether the current game supports it."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    required_fields = ()

    def __init__(self, service: SubscriptionService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        items = self._service.catalog()
        return ToolResult.ok({"event_types": items, "count": len(items)})


class SubscribeTool(Tool):
    """Subscribes to future events of a given canonical event type."""

    name = "subscribe"
    description = (
        "Subscribe to future notifications for an event type. Applies to future events only; "
        "reports if that condition is already active right now."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "event_type": {
                "type": "string",
                "description": "Canonical event type name (from get_event_types).",
            }
        },
        "required": ["event_type"],
        "additionalProperties": False,
    }
    required_fields = ()

    def __init__(self, service: SubscriptionService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        event_type = args.get("event_type")
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be a non-empty string")
        return ToolResult.ok(self._service.subscribe(event_type.strip()))


class UnsubscribeTool(Tool):
    """Unsubscribes from future events of a non-mandatory canonical event type."""

    name = "unsubscribe"
    description = (
        "Unsubscribe from future notifications for a non-mandatory event type. "
        "Mandatory events (red_flag, race_finished, telemetry_lost) cannot be unsubscribed."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "event_type": {
                "type": "string",
                "description": "Canonical event type name (from get_event_types).",
            }
        },
        "required": ["event_type"],
        "additionalProperties": False,
    }
    required_fields = ()

    def __init__(self, service: SubscriptionService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        event_type = args.get("event_type")
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be a non-empty string")
        return ToolResult.ok(self._service.unsubscribe(event_type.strip()))


class MuteForTool(Tool):
    """Temporarily mutes a non-mandatory event type for a number of laps."""

    name = "mute_for"
    description = (
        "Mute a non-mandatory event type for the specified number of laps from the current lap."
    )
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "event_type": {
                "type": "string",
                "description": "Canonical event type name (from get_event_types).",
            },
            "laps": {
                "type": "integer",
                "minimum": 1,
                "description": "Number of laps to mute notifications for.",
            },
        },
        "required": ["event_type", "laps"],
        "additionalProperties": False,
    }
    required_fields = ()

    def __init__(self, service: SubscriptionService) -> None:
        self._service = service

    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        event_type = args.get("event_type")
        laps = args.get("laps")
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be a non-empty string")
        if isinstance(laps, bool) or not isinstance(laps, int) or laps <= 0:
            raise ValueError("laps must be a positive integer")
        return ToolResult.ok(self._service.mute_for(event_type.strip(), laps))
