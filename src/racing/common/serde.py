"""Generic dict conversion for dataclass models, driven by their type hints.

``Serde`` gives a dataclass ``to_dict`` (enums become their values, nested models become
dicts) and ``from_dict`` (the reverse, filling missing keys from field defaults), so models
do not hand-write either.
"""

from __future__ import annotations

import functools
import types
from collections.abc import Callable, Mapping
from dataclasses import MISSING, asdict, fields, is_dataclass
from enum import Enum
from typing import Any, TypeVar, Union, get_args, get_origin, get_type_hints

T = TypeVar("T", bound="Serde")
Converter = Callable[[Any], Any]


def to_jsonable(value: Any) -> Any:
    """Dataclasses, enums and containers to JSON-safe primitives."""
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {k: to_jsonable(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    return value


def _identity(value: Any) -> Any:
    return value


def _converter(hint: Any) -> Converter:
    """A function turning a JSON value into the type ``hint`` describes."""
    origin, args = get_origin(hint), get_args(hint)
    if origin in (Union, types.UnionType):
        inner = [a for a in args if a is not type(None)]
        convert = _converter(inner[0]) if len(inner) == 1 else _identity
        return lambda v: None if v is None else convert(v)
    if origin is list:
        item = _converter(args[0]) if args else _identity
        return lambda v: [item(x) for x in v]
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            item = _converter(args[0])
            return lambda v: tuple(item(x) for x in v)
        items = [_converter(a) for a in args]
        return lambda v: tuple(c(x) for c, x in zip(items, v, strict=False))
    if origin is dict:
        value = _converter(args[1]) if len(args) == 2 else _identity
        return lambda v: {str(k): value(x) for k, x in v.items()}
    if isinstance(hint, type):
        if issubclass(hint, Enum):
            return hint
        if is_dataclass(hint) and issubclass(hint, Serde):
            return hint.from_dict
    return _identity


@functools.cache
def _field_converters(cls: type) -> tuple[tuple[str, Converter, Any], ...]:
    hints = get_type_hints(cls)
    out = []
    for f in fields(cls):
        if f.default is not MISSING:
            default: Any = f.default
        elif f.default_factory is not MISSING:
            default = f.default_factory
        else:
            default = MISSING
        out.append((f.name, _converter(hints[f.name]), default))
    return tuple(out)


def _pad_fixed_tuple(value: Any, default: Any) -> Any:
    """A fixed-length tuple read from shorter data keeps the default's remaining items."""
    if isinstance(default, tuple) and isinstance(value, tuple) and len(value) < len(default):
        return value + default[len(value):]
    return value


class Serde:
    """Mixin for dataclass models: ``to_dict`` / ``from_dict`` from the field type hints."""

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable(self)

    @classmethod
    def from_dict(cls: type[T], data: Mapping[str, Any]) -> T:
        kwargs: dict[str, Any] = {}
        # A class is hashable; mypy reads the dataclass instances' __hash__ = None.
        for name, convert, default in _field_converters(cls):  # type: ignore[arg-type]
            if name in data:
                kwargs[name] = _pad_fixed_tuple(convert(data[name]), default)
            elif default is MISSING:
                raise KeyError(f"{cls.__name__}.from_dict: missing {name!r}")
        return cls(**kwargs)
