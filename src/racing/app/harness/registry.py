"""Tool base contract and provider-agnostic ToolRegistry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from copy import deepcopy
from enum import StrEnum
from typing import Any

from racing.app.harness.records import ToolResult
from racing.common.canonical import Provenance
from racing.common.gemini_schema import sanitize_gemini_schema


class Tool(ABC):
    """Semantic tool exposed to the voice engineer LLM via ToolRegistry."""

    name: str
    description: str
    params_schema: dict[str, Any]
    required_fields: tuple[str, ...] = ()

    @abstractmethod
    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        """Execute the tool with validated JSON-like arguments."""


class ToolSchema(StrEnum):
    """How an LLM API wants tool definitions written (its function-calling dialect)."""

    CANONICAL = "canonical"  # this harness's own form, with required_fields
    OPENAI = "openai"  # chat completions
    OPENAI_REALTIME = "openai_realtime"
    GEMINI = "gemini"
    ANTHROPIC = "anthropic"


def _canonical_def(tool: Tool, schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "parameters": schema,
        "required_fields": list(tool.required_fields),
    }


def _openai_def(tool: Tool, schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": schema,
        },
    }


def _openai_realtime_def(tool: Tool, schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
        "parameters": schema,
    }


def _gemini_def(tool: Tool, schema: dict[str, Any]) -> dict[str, Any]:
    decl: dict[str, Any] = {
        "name": tool.name,
        "description": tool.description,
    }
    sanitized = sanitize_gemini_schema(schema)
    if sanitized.get("properties"):
        decl["parameters"] = sanitized
    return decl


def _anthropic_def(tool: Tool, schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "input_schema": schema,
    }


_FORMATTERS: dict[ToolSchema, Callable[[Tool, dict[str, Any]], dict[str, Any]]] = {
    ToolSchema.CANONICAL: _canonical_def,
    ToolSchema.OPENAI: _openai_def,
    ToolSchema.OPENAI_REALTIME: _openai_realtime_def,
    ToolSchema.GEMINI: _gemini_def,
    ToolSchema.ANTHROPIC: _anthropic_def,
}


def _format_provider_def(tool: Tool, provider: str) -> dict[str, Any]:
    try:
        formatter = _FORMATTERS[ToolSchema(provider)]
    except ValueError:
        raise ValueError(f"Unsupported function-calling provider: '{provider}'") from None
    return formatter(tool, deepcopy(tool.params_schema))


class ToolRegistry:
    """Registers semantic tools, filters by session capabilities, and exports provider schemas."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        """Register a Tool instance under its unique name."""
        if not tool.name:
            raise ValueError("Tool name must not be empty")
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool registration: '{tool.name}'")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        """Look up a registered tool by name."""
        return self._tools.get(name)

    def all_tools(self) -> list[Tool]:
        """Return all registered tools in registration order."""
        return list(self._tools.values())

    def for_session(self, capabilities: Mapping[str, Provenance]) -> list[Tool]:
        """Return tools whose required canonical fields are supported in capabilities."""
        available: list[Tool] = []
        for tool in self._tools.values():
            if all(
                capabilities.get(field_path, Provenance.UNAVAILABLE) != Provenance.UNAVAILABLE
                for field_path in tool.required_fields
            ):
                available.append(tool)
        return available

    def as_function_defs(
        self,
        provider: str = ToolSchema.CANONICAL,
        capabilities: Mapping[str, Provenance] | None = None,
    ) -> list[dict[str, Any]]:
        """Render capability-filtered tool schemas for the requested LLM provider."""
        tools = (
            self.for_session(capabilities)
            if capabilities is not None
            else self.all_tools()
        )
        return [_format_provider_def(tool, provider) for tool in tools]
