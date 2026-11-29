"""Editing config.yaml in place: set and unset dotted keys, validate, then write atomically.

With ``ruamel.yaml`` installed (the ``gui`` extra) the file's comments and key order survive;
without it the file is rewritten by PyYAML and comments are lost (``UpdateResult`` says which).
A result that does not load as ``AppConfig`` is never written.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from racing.common.config import AppConfig, _require_yaml_path, _yaml, from_mapping


@dataclass(frozen=True)
class UpdateResult:
    path: Path
    comments_kept: bool
    config: AppConfig


def _round_trip() -> Any | None:
    try:
        from ruamel.yaml import YAML
    except ImportError:
        return None
    rt = YAML(typ="rt")
    rt.preserve_quotes = True
    rt.width = 4096
    # Write None as "null" (ruamel's default is an empty value), the way the example file does.
    rt.representer.add_representer(
        type(None), lambda rep, _: rep.represent_scalar("tag:yaml.org,2002:null", "null")
    )
    return rt


def comments_supported() -> bool:
    return _round_trip() is not None


def read_raw(path: Path | str) -> dict[str, Any]:
    """The file's contents as plain mappings ({} when it does not exist or is empty)."""
    cfg_path = Path(path)
    if not cfg_path.exists():
        return {}
    loaded = _yaml().safe_load(cfg_path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _set(data: Any, dotted: str, value: Any) -> None:
    *parents, leaf = dotted.split(".")
    node = data
    for key in parents:
        child = node.get(key)
        if not isinstance(child, Mapping):
            child = type(data)()  # a CommentedMap under ruamel, a dict otherwise
            node[key] = child
        node = child
    node[leaf] = value


def _unset(data: Any, dotted: str) -> None:
    """Remove the key, then any parent mapping it leaves empty."""
    keys = dotted.split(".")
    trail = [data]
    for key in keys[:-1]:
        child = trail[-1].get(key)
        if not isinstance(child, Mapping):
            return
        trail.append(child)
    trail[-1].pop(keys[-1], None)
    for depth in range(len(keys) - 1, 0, -1):
        if trail[depth]:
            break
        trail[depth - 1].pop(keys[depth - 1], None)


def update_config(
    path: Path | str, set_values: Mapping[str, Any] | None = None, unset: Iterable[str] = (), *,
    dry_run: bool = False,
) -> UpdateResult:
    """Apply ``set_values`` (dotted path -> value) and ``unset`` (dotted paths) to the file.

    Raises ``ValueError`` (nothing written) when the result is not a valid config. With
    ``dry_run`` it only checks: the file is left as it is either way.
    """
    cfg_path = Path(path)
    _require_yaml_path(cfg_path)
    rt = _round_trip()
    raw = cfg_path.read_bytes() if cfg_path.exists() else b""
    text = raw.decode("utf-8").replace("\r\n", "\n")
    newline = "\r\n" if b"\r\n" in raw else "\n"
    if rt is not None:
        data = rt.load(text) if text.strip() else None
        if data is None:
            from ruamel.yaml.comments import CommentedMap

            data = CommentedMap()
    else:
        loaded = _yaml().safe_load(text) if text.strip() else None
        data = loaded if isinstance(loaded, dict) else {}

    for dotted, value in (set_values or {}).items():
        _set(data, dotted, value)
    for dotted in unset:
        _unset(data, dotted)
    config = from_mapping(AppConfig, data, "config")  # raises before anything is written

    if not dry_run:
        _write_atomically(cfg_path, data, rt, newline=newline)
    return UpdateResult(path=cfg_path, comments_kept=rt is not None, config=config)


def _write_atomically(path: Path, data: Any, rt: Any | None, *, newline: str) -> None:
    """Write via a temp file and rename (a crash never leaves half a file), keeping the line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as handle:
            if rt is not None:
                rt.dump(data, handle)
            else:
                handle.write(_yaml().safe_dump(data, sort_keys=False, allow_unicode=True))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
