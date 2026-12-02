"""ToolExecutor: one timed harness tool call, as every voice backend records it."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from racing.app.harness import Harness, ToolResult
from racing.common.units import elapsed_ms

logger = logging.getLogger("racing.app.agent.voice.tools")


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]
    result: ToolResult
    elapsed_ms: float

    def to_turn_entry(self) -> dict[str, Any]:
        """The entry a Turn keeps in ``tool_calls``."""
        return {"name": self.name, "arguments": dict(self.arguments), "result": self.result.to_dict()}


class ToolExecutor:
    def __init__(self, harness: Harness, clock: Callable[[], float]) -> None:
        self._harness = harness
        self._clock = clock

    def call(self, name: str, args: Mapping[str, Any]) -> ToolCall:
        start = self._clock()
        result = self._harness.call(name, args)
        took_ms = elapsed_ms(start, self._clock())
        logger.info(
            "Tool call %s(%s) -> available=%s (%.1fms)%s",
            name, dict(args), result.available, took_ms, "" if result.available else f" reason={result.reason}",
        )
        return ToolCall(name=name, arguments=dict(args), result=result, elapsed_ms=took_ms)
