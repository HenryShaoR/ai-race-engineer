"""Tool base contract and provider-agnostic ToolRegistry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from copy import deepcopy
from typing import Any, Mapping

from racing.app.harness.records import ToolResult
from racing.common.canonical import Provenance


class Tool(ABC):
    """Semantic tool exposed to the voice engineer LLM via ToolRegistry."""

    name: str
    description: str
    params_schema: dict[str, Any]
    required_fields: tuple[str, ...] = ()

    @abstractmethod
    def execute(self, args: Mapping[str, Any]) -> ToolResult:
        """Execute the tool with validated JSON-like arguments."""


_GEMINI_ALLOWED_SCHEMA_KEYS = frozenset(
    {"type", "format", "description", "nullable", "enum", "properties", "required", "items"}
)


def _sanitize_gemini_schema(node: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a JSON Schema dict into Gemini v1beta FunctionDeclaration Schema subset."""
    cleaned: dict[str, Any] = {}
    for key in _GEMINI_ALLOWED_SCHEMA_KEYS:
        if key not in node:
            continue
        val = node[key]
        if key == "type" and isinstance(val, str):
            cleaned[key] = val.upper()
        elif key == "properties" and isinstance(val, Mapping):
            sub_props = {
                str(prop_name): _sanitize_gemini_schema(prop_schema)
                for prop_name, prop_schema in val.items()
                if isinstance(prop_schema, Mapping)
            }
            if sub_props:
                cleaned[key] = sub_props
        elif key == "items" and isinstance(val, Mapping):
            cleaned[key] = _sanitize_gemini_schema(val)
        elif key == "required" and isinstance(val, list):
            req = [str(item) for item in val]
            if req:
                cleaned[key] = req
        else:
            cleaned[key] = deepcopy(val)

    hints: list[str] = []
    if "default" in node:
        hints.append(f"default: {node['default']}")
    if "minimum" in node:
        hints.append(f"min: {node['minimum']}")
    if "maximum" in node:
        hints.append(f"max: {node['maximum']}")
    if hints:
        desc = str(cleaned.get("description", "")).strip()
        hint_text = "(" + ", ".join(hints) + ")"
        cleaned["description"] = f"{desc} {hint_text}".strip()
    return cleaned


def _format_provider_def(tool: Tool, provider: str) -> dict[str, Any]:
    schema = deepcopy(tool.params_schema)
    if provider == "canonical":
        return {
            "name": tool.name,
            "description": tool.description,
            "parameters": schema,
            "required_fields": list(tool.required_fields),
        }
    if provider == "openai":
        return {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": schema,
            },
        }
    if provider == "openai_realtime":
        return {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": schema,
        }
    if provider == "gemini":
        decl: dict[str, Any] = {
            "name": tool.name,
            "description": tool.description,
        }
        sanitized = _sanitize_gemini_schema(schema)
        if sanitized.get("properties"):
            decl["parameters"] = sanitized
        return decl
    if provider == "anthropic":
        return {
            "name": tool.name,
            "description": tool.description,
            "input_schema": schema,
        }
    raise ValueError(f"Unsupported function-calling provider: '{provider}'")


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
        provider: str = "canonical",
        capabilities: Mapping[str, Provenance] | None = None,
    ) -> list[dict[str, Any]]:
        """Render capability-filtered tool schemas for the requested LLM provider."""
        tools = (
            self.for_session(capabilities)
            if capabilities is not None
            else self.all_tools()
        )
        return [_format_provider_def(tool, provider) for tool in tools]
