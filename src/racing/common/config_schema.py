"""A description of every config field, for editors: built from the config dataclasses.

``config_schema()`` walks ``AppConfig`` the way ``from_mapping`` loads it (type hints and
field metadata), so it never drifts from what loading accepts. Secret fields (API keys,
passwords) are marked and their defaults left out; ``mask_secrets`` hides their values.
"""

from __future__ import annotations

import inspect
import types
from collections.abc import Iterator
from dataclasses import Field, fields, is_dataclass
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

from racing.common.config import AppConfig
from racing.common.games import GAMES

SECRET_SET = {"__secret__": True, "set": True}
SECRET_UNSET = {"__secret__": True, "set": False}

_LEAF_TYPES: dict[Any, str] = {bool: "bool", int: "int", float: "float", str: "str", Path: "path"}


def unwrap_optional(hint: Any) -> tuple[Any, bool]:
    if get_origin(hint) in (Union, types.UnionType):
        inner = [a for a in get_args(hint) if a is not type(None)]
        return inner[0], len(inner) < len(get_args(hint))
    return hint, False


def _plain(value: Any) -> Any:
    return str(value).replace("\\", "/") if isinstance(value, Path) else value


def _section(cls: type, default: Any) -> dict[str, Any]:
    hints = get_type_hints(cls)
    defaults = default if default is not None else cls()
    doc = inspect.cleandoc(cls.__doc__ or "")
    if doc.startswith(f"{cls.__name__}("):
        doc = ""  # the signature dataclasses write when a class has no docstring
    return {
        "type": "object",
        "doc": doc,
        "fields": {f.name: _node(hints[f.name], f, getattr(defaults, f.name)) for f in fields(cls) if f.init},
    }


def _node(hint: Any, f: Field, default: Any) -> dict[str, Any]:
    inner, nullable = unwrap_optional(hint)
    meta = f.metadata
    if isinstance(inner, type) and is_dataclass(inner):
        # An optional section whose default is None (e.g. history_stt): describe its fields anyway.
        section = _section(inner, default if default is not None else inner())
        section.update(nullable=nullable, default_null=default is None)
        return section
    node: dict[str, Any] = {"type": _LEAF_TYPES.get(inner, "str"), "nullable": nullable}
    if meta.get("secret"):
        node["secret"] = True
    else:
        node["default"] = _plain(default)  # the value a default-built section holds (after __post_init__)
    if meta.get("auto"):
        node["auto"] = True
    if meta.get("choices"):
        node["choices"] = sorted(meta["choices"])
    return node


def config_schema() -> dict[str, Any]:
    """The schema tree of ``AppConfig``, plus which ``sampler.games`` section each game uses."""
    schema = _section(AppConfig, None)
    schema["games_index"] = {game_id: rules.config_section for game_id, rules in sorted(GAMES.items())}
    return schema


def secret_paths(schema: dict[str, Any] | None = None, prefix: str = "") -> Iterator[str]:
    """Dotted paths of every secret field, e.g. ``voice.providers.gemini.api_key``."""
    node = schema if schema is not None else config_schema()
    for name, child in node.get("fields", {}).items():
        path = f"{prefix}{name}"
        if child.get("type") == "object":
            yield from secret_paths(child, f"{path}.")
        elif child.get("secret"):
            yield path


def get_path(data: Any, path: str) -> tuple[bool, Any]:
    """(found, value) for a dotted path into nested mappings."""
    node = data
    for key in path.split("."):
        if not isinstance(node, dict) or key not in node:
            return False, None
        node = node[key]
    return True, node


def mask_secrets(data: dict[str, Any], paths: list[str] | None = None) -> dict[str, Any]:
    """A deep copy of ``data`` with each secret replaced by ``{"__secret__": true, "set": bool}``."""
    masked = _deep_copy(data)
    for path in paths if paths is not None else list(secret_paths()):
        found, value = get_path(masked, path)
        if found:
            parent_path, _, key = path.rpartition(".")
            parent = get_path(masked, parent_path)[1] if parent_path else masked
            parent[key] = SECRET_SET if value not in (None, "") else SECRET_UNSET
    return masked


def _deep_copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    return _plain(value)
