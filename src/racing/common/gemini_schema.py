"""Gemini FunctionDeclaration JSON Schema sanitizer shared across voice backends."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

_GEMINI_ALLOWED_SCHEMA_KEYS = frozenset(
    {"type", "format", "description", "nullable", "enum", "properties", "required", "items"}
)


def sanitize_gemini_schema(node: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a JSON Schema dict into Gemini v1beta FunctionDeclaration Schema subset."""
    cleaned: dict[str, Any] = {}
    for key in _GEMINI_ALLOWED_SCHEMA_KEYS:
        if key in node:
            val = _sanitize_value(key, node[key])
            if val is not _DROP:
                cleaned[key] = val
    _add_range_hints(cleaned, node)
    return cleaned


_DROP = object()


def _sanitize_value(key: str, val: Any) -> Any:
    """The Gemini form of one allowed schema key; ``_DROP`` for an empty one."""
    if key == "type" and isinstance(val, str):
        return val.upper()
    if key == "properties" and isinstance(val, Mapping):
        props = {str(name): sanitize_gemini_schema(sub) for name, sub in val.items() if isinstance(sub, Mapping)}
        return props or _DROP
    if key == "items" and isinstance(val, Mapping):
        return sanitize_gemini_schema(val)
    if key == "required" and isinstance(val, list):
        return [str(item) for item in val] or _DROP
    return deepcopy(val)


def _add_range_hints(cleaned: dict[str, Any], node: Mapping[str, Any]) -> None:
    """Gemini has no default/minimum/maximum: say them in the description instead."""
    hints = [f"{label}: {node[key]}" for key, label in (("default", "default"), ("minimum", "min"),
                                                          ("maximum", "max")) if key in node]
    if hints:
        desc = str(cleaned.get("description", "")).strip()
        cleaned["description"] = f"{desc} ({', '.join(hints)})".strip()


def sanitize_gemini_function_declarations(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sanitize a list of function declarations for Gemini v1beta REST/WebSocket APIs."""
    sanitized_tools: list[dict[str, Any]] = []
    for raw in tools:
        decl = deepcopy(raw)
        params = decl.pop("parameters", None)
        if isinstance(params, Mapping):
            cleaned = sanitize_gemini_schema(params)
            if cleaned.get("properties"):
                decl["parameters"] = cleaned
        sanitized_tools.append(decl)
    return sanitized_tools
