"""Roles: the host PC has full access; other devices on the network view live and past telemetry only."""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestClient

from racing.app.harness.records import ConversationTurnRecord
from racing.app.harness.repositories.sqlite import SqliteConversationRepository
from racing.common.db import connect_db
from racing.gui.access import AccessPolicy, FixedRole, Role
from racing.gui.context import GUI
from tests.support.gui import run_gui

VIEWER = FixedRole(Role.VIEWER)

HOST_ONLY = [
    ("GET", "/api/config"),
    ("PUT", "/api/config"),
    ("POST", "/api/voice/bind"),
    ("GET", "/api/recordings"),
    ("POST", "/api/processes/sampler/start"),
    ("POST", "/api/processes/agent/stop"),
    ("GET", "/api/processes/sampler/logs"),
    ("POST", "/api/db/profile"),
    ("GET", "/api/live/tools"),
    ("GET", "/api/sessions/{sid}/conversation"),
    ("DELETE", "/api/sessions/{sid}"),
]

VIEWABLE = [
    "/api/status",
    "/api/games",
    "/api/sessions",
    "/api/sessions/{sid}",
    "/api/sessions/{sid}/laps",
    "/api/sessions/{sid}/samples?fields=own_car.speed_kph&max_points=4",
    "/api/sessions/{sid}/frames",
    "/api/sessions/{sid}/summary",
    "/api/sessions/{sid}/traces",
    "/api/sessions/{sid}/timeline",
    "/api/live/snapshot",
    "/api/live/pit-estimate",
]


def _session_id(settings) -> int:
    conn = connect_db(settings.live_db)
    try:
        return conn.execute("SELECT MAX(id) FROM sessions").fetchone()[0]
    finally:
        conn.close()


def _add_radio_turn(settings, sid: int) -> None:
    conn = connect_db(settings.live_db)
    try:
        SqliteConversationRepository(conn).append(
            ConversationTurnRecord(id=None, session_id=sid, created_at=0.0, text_in="box?", text_out="stay out")
        )
    finally:
        conn.close()


@pytest.mark.parametrize(("address", "role"), [("127.0.0.1", Role.HOST), ("::1", Role.HOST),
                                               ("192.168.1.20", Role.VIEWER), ("", Role.VIEWER)])
def test_the_host_is_the_pc_running_the_gui(address, role) -> None:
    class Request:
        remote = address

    assert AccessPolicy().role(Request()) is role


def test_a_viewer_is_refused_every_control_and_the_radio(settings) -> None:
    sid = _session_id(settings)

    async def scenario(client: TestClient) -> None:
        for method, url in HOST_ONLY:
            resp = await client.request(method, url.format(sid=sid), json={})
            assert resp.status == 403, url
            assert "View only" in (await resp.json())["error"]
        assert (await client.get(f"/api/sessions/{sid}")).status == 200  # the refused DELETE removed nothing

    run_gui(settings, scenario, access=VIEWER)


def test_a_viewer_sees_live_and_past_telemetry(settings) -> None:
    sid = _session_id(settings)

    async def scenario(client: TestClient) -> None:
        for url in VIEWABLE:
            assert (await client.get(url.format(sid=sid))).status == 200, url

    run_gui(settings, scenario, access=VIEWER)


def test_a_viewers_status_has_no_processes_paths_or_config(settings) -> None:
    async def scenario(client: TestClient) -> None:
        body = await (await client.get("/api/status")).json()
        assert body["role"] == "viewer" and body["db_profile"] == "live" and body["active_session"]
        assert not {"processes", "db_path", "config_error"} & body.keys()

    run_gui(settings, scenario, access=VIEWER)


def test_the_host_status_says_it_is_the_host(settings) -> None:
    async def scenario(client: TestClient) -> None:
        body = await (await client.get("/api/status")).json()
        assert body["role"] == "host" and "processes" in body and "db_path" in body

    run_gui(settings, scenario)


@pytest.mark.parametrize(("access", "kinds"), [(None, {"event", "turn"}), (VIEWER, {"event"})])
def test_the_timeline_has_radio_turns_only_for_the_host(settings, access, kinds) -> None:
    sid = _session_id(settings)
    _add_radio_turn(settings, sid)

    async def scenario(client: TestClient) -> None:
        items = (await (await client.get(f"/api/sessions/{sid}/timeline")).json())["items"]
        assert {item["kind"] for item in items} == kinds

    run_gui(settings, scenario, access=access)


def test_a_viewers_snapshot_has_no_radio_agent_or_processes(settings) -> None:
    _add_radio_turn(settings, _session_id(settings))

    async def scenario(client: TestClient) -> None:
        snap = await (await client.get("/api/live/snapshot")).json()
        assert snap["session"] and snap["events"] and snap["domains"]
        assert snap["processes"] == snap["turns"] == snap["decisions"] == [] and snap["agent_status"] is None

    run_gui(settings, scenario, access=VIEWER)


def test_a_viewers_websocket_carries_only_telemetry(settings) -> None:
    _add_radio_turn(settings, _session_id(settings))

    async def scenario(client: TestClient) -> None:
        ws = await client.ws_connect("/ws")
        await ws.send_str(json.dumps({"t": "sub", "topics": ["state", "events", "turns", "proc", "agent",
                                                             "log:sampler"]}))
        hello = json.loads((await ws.receive(timeout=5)).data)
        while hello["t"] != "hello":  # the hub may announce the session first
            hello = json.loads((await ws.receive(timeout=5)).data)
        assert hello["session"] and hello["events"] and hello["domains"]
        assert hello["processes"] == hello["turns"] == hello["decisions"] == [] and hello["agent_status"] is None
        [live_client] = client.server.app[GUI].hub.clients
        assert live_client.topics == {"state", "events"}
        await ws.close()

    run_gui(settings, scenario, access=VIEWER)
