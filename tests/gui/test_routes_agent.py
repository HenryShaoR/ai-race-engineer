"""Queuing commands for the running engineer, and reading their outcome."""

from __future__ import annotations

import asyncio
import time

from aiohttp.test_utils import TestClient, TestServer

from racing.app.harness.repositories.agent_state import SqliteAgentStateRepository
from racing.common.db import apply_migrations, connect_db
from racing.gui.app import create_app


def _run(settings, scenario) -> None:
    async def main() -> None:
        async with TestClient(TestServer(create_app(settings))) as client:
            await scenario(client)

    asyncio.run(main())


def _publish(settings, *, running: bool, age_s: float = 0.0) -> SqliteAgentStateRepository:
    conn = connect_db(settings.live_db)
    apply_migrations(conn)
    repo = SqliteAgentStateRepository(conn)
    repo.set_status({"running": running}, time.time() - age_s)
    return repo


def test_a_command_is_queued_for_a_running_engineer_and_its_outcome_read_back(settings) -> None:
    repo = _publish(settings, running=True)

    async def scenario(client: TestClient) -> None:
        resp = await client.post("/api/agent/commands", json={"kind": "text_message", "payload": {"text": " Box? "}})
        assert resp.status == 200
        command_id = (await resp.json())["id"]
        assert (await (await client.get(f"/api/agent/commands/{command_id}")).json())["status"] == "pending"
        taken = repo.take_pending_commands(time.time())
        assert taken[0]["payload"] == {"text": "Box?"}
        repo.complete_command(command_id, ok=True, result={"text_out": "Box, box."}, completed_at=time.time())
        done = await (await client.get(f"/api/agent/commands/{command_id}")).json()
        assert done["status"] == "done" and done["result"]["text_out"] == "Box, box."
        assert (await client.get("/api/agent/commands/999")).status == 404

    _run(settings, scenario)


def test_commands_are_refused_without_a_live_engineer_or_with_bad_input(settings) -> None:
    async def scenario(client: TestClient) -> None:
        cancel = {"kind": "cancel_speech"}
        assert (await client.post("/api/agent/commands", json=cancel)).status == 409  # never started
        _publish(settings, running=True, age_s=10.0)
        assert (await client.post("/api/agent/commands", json=cancel)).status == 409  # stopped publishing
        _publish(settings, running=False)
        assert (await client.post("/api/agent/commands", json=cancel)).status == 409  # stopped cleanly
        _publish(settings, running=True)
        assert (await client.post("/api/agent/commands", json=cancel)).status == 200
        assert (await client.post("/api/agent/commands", json={"kind": "shutdown"})).status == 400
        empty = {"kind": "text_message", "payload": {"text": "  "}}
        assert (await client.post("/api/agent/commands", json=empty)).status == 400

    _run(settings, scenario)
