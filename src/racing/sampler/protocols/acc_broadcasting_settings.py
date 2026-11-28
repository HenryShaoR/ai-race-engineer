"""ACC's broadcasting.json: the UDP port and passwords the game's broadcasting API uses."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class BroadcastingSettings:
    port: int
    connection_password: str
    command_password: str
    path: Path | None


def default_broadcasting_json() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / "Documents" / "Assetto Corsa Competizione" / "Config" / "broadcasting.json"


def read_broadcasting_json(path: Path | None = None) -> BroadcastingSettings | None:
    """Read ACC's broadcasting.json (usually UTF-16 LE). Returns None if missing or unreadable."""
    target = path or default_broadcasting_json()
    try:
        raw = target.read_bytes()
    except OSError:
        return None
    text = None
    for encoding in ("utf-16", "utf-8-sig"):
        try:
            text = raw.decode(encoding)
            json.loads(text)
            break
        except (UnicodeDecodeError, ValueError):
            text = None
    if text is None:
        return None
    data = json.loads(text)
    if not isinstance(data, dict):
        return None
    try:
        port = int(data.get("updListenerPort", 0))
    except (TypeError, ValueError):
        port = 0
    return BroadcastingSettings(
        port=port,
        connection_password=str(data.get("connectionPassword", "")),
        command_password=str(data.get("commandPassword", "")),
        path=target,
    )
