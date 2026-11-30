"""Commands for the running engineer: a typed message, a test callout, stopping its speech.

The GUI queues a command in the database and the agent runs it (``racing.app.agent.commands``);
``GET`` reads back its outcome. A command needs an engineer that is running now: one queued while
none is would only expire.
"""

from __future__ import annotations

import time

from aiohttp import web

from racing.app.harness.repositories.agent_state import COMMAND_KINDS, SqliteAgentStateRepository
from racing.gui.context import GUI, json_error

routes = web.RouteTableDef()
# The agent publishes its status every 0.25 s; older than this, it has stopped or hung.
STATUS_FRESH_S = 3.0
MAX_TEXT_CHARS = 500


def _agent_is_live(status: dict | None) -> bool:
    return bool(status and status.get("running") and time.time() - status["updated_at"] <= STATUS_FRESH_S)


def _payload(kind: str, raw: object) -> dict:
    payload = dict(raw) if isinstance(raw, dict) else {}
    if kind in ("text_message", "say"):
        text = str(payload.get("text") or "").strip()
        if not text:
            raise json_error(400, "Type a message first")
        if len(text) > MAX_TEXT_CHARS:
            raise json_error(400, f"Keep the message under {MAX_TEXT_CHARS} characters")
        return {"text": text}
    if kind == "test_callout":
        return {"event_type": str(payload.get("event_type") or "")}
    return {}


@routes.post("/api/agent/commands")
async def enqueue(request: web.Request) -> web.Response:
    body = await request.json() if request.can_read_body else {}
    kind = str(body.get("kind", ""))
    if kind not in COMMAND_KINDS:
        raise json_error(400, f"kind must be one of {sorted(COMMAND_KINDS)}")
    payload = _payload(kind, body.get("payload"))

    def run(conn):
        repo = SqliteAgentStateRepository(conn)
        if not _agent_is_live(repo.status()):
            return None
        return repo.enqueue_command(kind, payload, time.time())

    command_id = await request.app[GUI].db.run(run)
    if command_id is None:
        raise json_error(409, "The engineer is not running")
    return web.json_response({"id": command_id})


@routes.get("/api/agent/commands/{command_id:\\d+}")
async def get_command(request: web.Request) -> web.Response:
    command_id = int(request.match_info["command_id"])
    command = await request.app[GUI].db.run(lambda conn: SqliteAgentStateRepository(conn).command(command_id))
    if command is None:
        raise json_error(404, "No such command")
    return web.json_response(command)
