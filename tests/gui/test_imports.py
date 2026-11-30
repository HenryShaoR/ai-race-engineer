"""Importing a recording into the replay database from the GUI (a real sampler process)."""

from __future__ import annotations

import asyncio
import sqlite3

from aiohttp.test_utils import TestClient, TestServer

from racing.common.recording import read_recording_header
from racing.gui.app import create_app
from racing.gui.context import GUI
from racing.gui.supervisor import ProcState


async def _finished(client: TestClient, timeout_s: float = 60.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        info = await (await client.get("/api/recordings/import")).json()
        if info["state"] != "running":
            return info
        assert asyncio.get_running_loop().time() < deadline, "import timed out"
        await asyncio.sleep(0.2)


def _run(settings, scenario) -> None:
    async def main() -> None:
        async with TestClient(TestServer(create_app(settings))) as client:
            await scenario(client)

    asyncio.run(main())


def test_a_recording_is_imported_at_its_recorded_time_and_only_once(settings, recording) -> None:
    async def scenario(client: TestClient) -> None:
        resp = await client.post("/api/recordings/import", json={"replay_path": recording.name})
        assert resp.status == 200 and (await resp.json())["state"] == "running"
        info = await _finished(client)
        assert info["state"] == "done", info
        again = await client.post("/api/recordings/import", json={"replay_path": recording.name})
        assert again.status == 409 and "imported already" in (await again.json())["error"]

    _run(settings, scenario)
    conn = sqlite3.connect(settings.replay_db)
    started_at, ended_at = conn.execute("SELECT started_at, ended_at FROM sessions").fetchone()
    laps = conn.execute("SELECT COUNT(*) FROM laps").fetchone()[0]
    conn.close()
    recorded = read_recording_header(recording).created_at
    assert recorded <= started_at <= ended_at <= recorded + 60 and laps > 0


def test_an_import_waits_for_a_replay_writing_the_same_database(settings, recording) -> None:
    async def scenario(client: TestClient) -> None:
        sampler = client.server.app[GUI].supervisor.get("sampler")
        sampler.state, sampler.meta = ProcState.RUNNING, {"db_profile": "replay"}
        resp = await client.post("/api/recordings/import", json={"replay_path": recording.name})
        assert resp.status == 409
        sampler.meta = {"db_profile": "live"}  # recording a live race: the other database, so fine
        assert (await client.post("/api/recordings/import", json={"replay_path": recording.name})).status == 200
        await _finished(client)
        sampler.state = ProcState.STOPPED

    _run(settings, scenario)


def test_a_broken_recording_is_refused_or_fails_with_its_reason(settings, recording) -> None:
    bad_header = recording.parent / "bad_header.rec"
    bad_header.write_bytes(b"AREREC01" + (4).to_bytes(4, "little") + b"{}{}")
    truncated = recording.parent / "truncated.rec"
    truncated.write_bytes(recording.read_bytes()[:300])  # cut off in the middle of a record

    async def scenario(client: TestClient) -> None:
        resp = await client.post("/api/recordings/import", json={"replay_path": bad_header.name})
        assert resp.status == 400 and "Not a readable recording" in (await resp.json())["error"]
        assert (await client.post("/api/recordings/import", json={"replay_path": truncated.name})).status == 200
        info = await _finished(client)
        assert info["state"] == "failed" and "Truncated" in info["error"], info

    _run(settings, scenario)


def test_a_replay_waits_for_a_running_import(settings, recording) -> None:
    async def scenario(client: TestClient) -> None:
        importer = client.server.app[GUI].importer
        importer.state, importer.recording = "running", "other.rec"
        body = {"mode": "replay", "replay_path": recording.name, "speed": 0}
        resp = await client.post("/api/processes/sampler/start", json=body)
        assert resp.status == 409 and "other.rec" in (await resp.json())["error"]
        importer.state = "idle"

    _run(settings, scenario)
