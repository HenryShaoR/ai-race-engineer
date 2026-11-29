"""Helpers for filling ctypes structs in synthetic shared-memory blocks."""

from __future__ import annotations

import ctypes
from typing import Any


def set_wstr(arr: ctypes.Array, text: str) -> None:
    """Write ``text`` into a wchar array, leaving the terminator."""
    for i, ch in enumerate(text[: len(arr) - 1]):
        arr[i] = ord(ch)


def fill_struct(obj: Any, values: dict[str, Any]) -> Any:
    """Set struct fields from a dict; strings become UTF-8 bytes, sequences fill arrays."""
    for name, value in values.items():
        if isinstance(value, str):
            value = value.encode("utf-8")
        if isinstance(value, (list, tuple)):
            arr = getattr(obj, name)
            for i, v in enumerate(value):
                arr[i] = v.encode("utf-8") if isinstance(v, str) else v
        else:
            setattr(obj, name, value)
    return obj
