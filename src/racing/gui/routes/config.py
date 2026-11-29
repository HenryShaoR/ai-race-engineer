"""Reading and editing config.yaml (the file every process loads at startup).

Secrets never leave the server: they are sent as ``{"__secret__": true, "set": bool}``, and a
save that sends that marker back (or leaves the key out) keeps the stored value. Edits are
``{"set": {dotted: value}, "unset": [dotted]}``; ``update_config`` validates before writing.
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict
from typing import Any

from aiohttp import web

from racing.common.config import CONFIG_PATH, AppConfig, load_config
from racing.common.config_file import comments_supported, read_raw, update_config
from racing.common.config_schema import config_schema, mask_secrets
from racing.common.voice_catalog import voice_catalog
from racing.gui.config_help import example_help
from racing.gui.context import GUI, GuiContext, json_error

routes = web.RouteTableDef()
EXAMPLE_NAME = "config.example.yaml"
# Which processes read each top-level section (they load the config only when they start).
_READERS: dict[str, tuple[str, ...]] = {
    "db": ("sampler", "agent"), "log_level": ("sampler", "agent"), "sampler": ("sampler", "agent"),
    "voice": ("agent",), "gui": ("gui",),
}
_ERROR_PATH = re.compile(r"\b(?:config\.)?([a-z_]+(?:\.[a-z_0-9]+)+)")


def _config_path(gui: GuiContext):
    return gui.settings.workdir / CONFIG_PATH


def _with_help(node: dict[str, Any], help_by_key: dict[str, str], prefix: str = "") -> dict[str, Any]:
    for name, child in node.get("fields", {}).items():
        path = f"{prefix}{name}"
        if path in help_by_key:
            child["help"] = help_by_key[path]
        if child.get("type") == "object":
            _with_help(child, help_by_key, f"{path}.")
    return node


@routes.get("/api/config/schema")
async def get_schema(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    schema = _with_help(config_schema(), example_help(gui.settings.workdir / EXAMPLE_NAME))
    return web.json_response(schema)


def _load(gui: GuiContext) -> tuple[AppConfig, str | None]:
    path = _config_path(gui)
    try:
        return (load_config(path) if path.exists() else AppConfig()), None
    except (ValueError, OSError) as exc:
        return AppConfig(), str(exc)


@routes.get("/api/config")
async def get_config(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    path = _config_path(gui)
    effective, error = _load(gui)
    return web.json_response({
        "path": str(path),
        "exists": path.exists(),
        "mtime": path.stat().st_mtime if path.exists() else None,
        "comments_supported": comments_supported(),
        "load_error": error,
        "values": mask_secrets(read_raw(path)),
        "effective": mask_secrets(asdict(effective)),
    })


def _parse_edit(body: Any) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(body, dict):
        raise json_error(400, "Expected {\"set\": {...}, \"unset\": [...]}")
    set_values = body.get("set", {})
    unset = body.get("unset", [])
    if not isinstance(set_values, dict) or not isinstance(unset, list):
        raise json_error(400, "set must be an object and unset a list")
    # A secret sent back as its marker means "keep what is stored".
    kept = {k: v for k, v in set_values.items() if not (isinstance(v, dict) and v.get("__secret__"))}
    return kept, [str(key) for key in unset]


def _invalid(exc: ValueError) -> web.HTTPException:
    message = str(exc)
    match = _ERROR_PATH.search(message)
    error = {"path": match.group(1) if match else None, "message": message}
    return web.HTTPUnprocessableEntity(
        text=web.json_response({"error": message, "errors": [error]}).text, content_type="application/json"
    )


@routes.post("/api/config/validate")
async def validate_config(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    set_values, unset = _parse_edit(await request.json())
    try:
        update_config(_config_path(gui), set_values, unset, dry_run=True)
    except ValueError as exc:
        raise _invalid(exc) from None
    return web.json_response({"ok": True})


def _restart_required(gui: GuiContext, keys: list[str], saved_at: float) -> list[str]:
    readers = {name for key in keys for name in _READERS.get(key.split(".")[0], ())}
    running = [proc.name for proc in gui.supervisor.procs.values()
               if proc.running and (proc.started_at or 0) < saved_at and proc.name in readers]
    return running + (["gui"] if "gui" in readers else [])


@routes.put("/api/config")
async def save_config(request: web.Request) -> web.Response:
    gui = request.app[GUI]
    set_values, unset = _parse_edit(await request.json())
    try:
        result = update_config(_config_path(gui), set_values, unset)
    except ValueError as exc:
        raise _invalid(exc) from None
    gui.settings.config_error = None
    return web.json_response({
        "saved": True,
        "path": str(result.path),
        "comments_kept": result.comments_kept,
        "restart_required": _restart_required(gui, [*set_values, *unset], time.time()),
    })


@routes.get("/api/config/catalog")
async def get_catalog(request: web.Request) -> web.Response:
    """Known models and voices per provider (choices for the voice settings)."""
    return web.json_response(voice_catalog())


@routes.get("/api/config/example")
async def get_example(request: web.Request) -> web.Response:
    path = request.app[GUI].settings.workdir / EXAMPLE_NAME
    if not path.is_file():
        raise json_error(404, f"{EXAMPLE_NAME} not found in {path.parent}")
    return web.Response(text=path.read_text(encoding="utf-8"), content_type="text/yaml")
