"""Gemini FunctionDeclaration JSON Schema sanitizer shared across voice backends."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

_GEMINI_ALLOWED_SCHEMA_KEYS = frozenset(
    {"type", "format", "description", "nullable", "enum", "properties", "required", "items"}
)


def sanitize_gemini_schema(node: Mapping[str, Any]) -> dict[str, Any]:  # noqa: C901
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
                str(prop_name): sanitize_gemini_schema(prop_schema)
                for prop_name, prop_schema in val.items()
                if isinstance(prop_schema, Mapping)
            }
            if sub_props:
                cleaned[key] = sub_props
        elif key == "items" and isinstance(val, Mapping):
            cleaned[key] = sanitize_gemini_schema(val)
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
