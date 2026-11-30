"""LivePoller and LiveClient: what reaches a browser, and when."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from racing.common.db import UPSERT_CURRENT_STATE, UPSERT_HEARTBEAT, apply_migrations, connect_db
from racing.gui.live import LiveClient, LivePoller


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def conn() -> sqlite3.Connection:
    db = connect_db(":memory:")
    apply_migrations(db)
    return db


def _session(conn: sqlite3.Connection, uid: str) -> int:
    cur = conn.execute(
        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities)"
        " VALUES (?, 'f1', 'monza', 'race', 1, '{}')",
        (uid,),
    )
    conn.commit()
    return int(cur.lastrowid)


def _state(conn: sqlite3.Connection, sid: int, domain: str, seq: int, **payload: object) -> None:
    conn.execute(UPSERT_CURRENT_STATE, (sid, domain, json.dumps(payload), 1.0, seq))
    conn.commit()


def _types(messages: list[dict]) -> list[str]:
    return [m["t"] for m in messages]


def test_first_poll_announces_the_session_and_sends_all_state(conn) -> None:
    sid = _session(conn, "a")
    _state(conn, sid, "own_car", 1, speed_kph=200)
    _state(conn, sid, "fuel", 2, fuel_in_tank_kg=40)
    poller = LivePoller(clock=Clock())
    messages = poller.poll(conn)
    assert _types(messages) == ["session", "state"]
    assert messages[0]["session"]["id"] == sid
    assert set(messages[1]["domains"]) == {"own_car", "fuel"}
    assert poller.poll(conn) == []  # nothing changed


def test_only_changed_domains_are_sent(conn) -> None:
    sid = _session(conn, "a")
    _state(conn, sid, "own_car", 1, speed_kph=200)
    _state(conn, sid, "fuel", 2, fuel_in_tank_kg=40)
    clock = Clock()
    poller = LivePoller(clock=clock)
    poller.poll(conn)
    clock.now += 1.0
    _state(conn, sid, "own_car", 3, speed_kph=210)
    (msg,) = poller.poll(conn)
    assert msg["t"] == "state" and list(msg["domains"]) == ["own_car"]
    assert msg["domains"]["own_car"]["payload"] == {"speed_kph": 210}


def test_rate_capped_domains_arrive_once_their_window_passes(conn) -> None:
    sid = _session(conn, "a")
    clock = Clock()
    poller = LivePoller(clock=clock)
    _state(conn, sid, "weather", 1, rain_pct=0)
    poller.poll(conn)  # sent at t=100; weather is capped at 1 Hz
    clock.now += 0.2
    _state(conn, sid, "weather", 2, rain_pct=10)
    assert poller.poll(conn) == []  # held back
    clock.now += 0.9
    (msg,) = poller.poll(conn)  # no new row, but the held-back value is now due
    assert msg["domains"]["weather"]["payload"] == {"rain_pct": 10}


def test_a_new_session_resets_the_stream(conn) -> None:
    first = _session(conn, "a")
    _state(conn, first, "own_car", 5, speed_kph=200)
    poller = LivePoller(clock=Clock())
    poller.poll(conn)
    second = _session(conn, "b")
    _state(conn, second, "own_car", 1, speed_kph=90)
    messages = poller.poll(conn)
    assert _types(messages) == ["session", "state"]
    assert messages[0]["session"]["id"] == second
    assert messages[1]["sid"] == second


def test_a_sampler_restart_resets_the_stream(conn) -> None:
    sid = _session(conn, "a")
    _state(conn, sid, "own_car", 50, speed_kph=200)
    poller = LivePoller(clock=Clock())
    poller.poll(conn)
    # A restarted sampler resumes the session with its seq counter back near 0.
    conn.execute("DELETE FROM current_state")
    _state(conn, sid, "own_car", 2, speed_kph=120)
    messages = poller.poll(conn)
    assert _types(messages) == ["session", "state"]
    assert messages[1]["domains"]["own_car"]["payload"] == {"speed_kph": 120}


def test_heartbeat_on_change_and_every_second(conn) -> None:
    clock = Clock()
    poller = LivePoller(clock=clock, wall=lambda: 12.5)
    conn.execute(UPSERT_HEARTBEAT, (10.0, "f1", "running"))
    conn.commit()
    (msg,) = poller.poll(conn)
    assert msg == {"t": "heartbeat", "status": "running", "game_id": "f1", "updated_at": 10.0, "age_s": 2.5}
    clock.now += 0.1
    assert poller.poll(conn) == []
    conn.execute(UPSERT_HEARTBEAT, (10.1, "f1", "stopped"))
    conn.commit()
    assert [m["status"] for m in poller.poll(conn)] == ["stopped"]
    clock.now += 1.0
    assert _types(poller.poll(conn)) == ["heartbeat"]


def test_events_and_turns_stream_after_the_session_tail(conn) -> None:
    sid = _session(conn, "a")
    poller = LivePoller(clock=Clock())
    poller.poll(conn)
    conn.execute(
        "INSERT INTO events (session_id, type, priority, lap, created_at, payload) VALUES (?, 'low_fuel', 1, 3, 5.0, '{}')",
        (sid,),
    )
    conn.execute(
        "INSERT INTO conversation_turns (session_id, created_at, lap, turn_kind, text_in, text_out, tool_calls,"
        " cancelled, latency_ms) VALUES (?, 6.0, 3, 'driver', 'fuel?', 'two laps', '[]', 0, '{}')",
        (sid,),
    )
    conn.commit()
    messages = poller.poll(conn)
    assert _types(messages) == ["event", "turn"]
    assert messages[0]["event"]["type"] == "low_fuel"
    assert messages[1]["turn"]["text_out"] == "two laps"
    assert poller.poll(conn) == []


def _drain(client: LiveClient) -> list[dict]:
    return asyncio.run(asyncio.wait_for(client.next_batch(), timeout=1))


def test_a_slow_client_gets_only_the_latest_state() -> None:
    client = LiveClient()
    client.topics = {"state"}
    for speed in (100, 150, 200):
        client.offer({"t": "state", "sid": 1, "domains": {"own_car": {"payload": {"speed_kph": speed}}}})
    client.offer({"t": "state", "sid": 1, "domains": {"fuel": {"payload": {"kg": 9}}}})
    (msg,) = _drain(client)
    assert msg["domains"]["own_car"]["payload"] == {"speed_kph": 200}
    assert set(msg["domains"]) == {"own_car", "fuel"}


def test_a_session_reset_drops_the_old_sessions_state_and_comes_first() -> None:
    client = LiveClient()
    client.topics = {"state", "events"}
    client.offer({"t": "state", "sid": 1, "domains": {"own_car": {"payload": {"speed_kph": 1}}}})
    client.offer({"t": "session", "session": {"id": 2}})
    client.offer({"t": "state", "sid": 2, "domains": {"fuel": {"payload": {"kg": 3}}}})
    batch = _drain(client)
    assert _types(batch) == ["session", "state"]
    assert batch[1]["sid"] == 2 and set(batch[1]["domains"]) == {"fuel"}


def test_topics_filter_messages_and_hello_goes_first() -> None:
    client = LiveClient()
    client.topics = {"events", "log:agent"}
    client.offer({"t": "state", "sid": 1, "domains": {}})
    client.offer({"t": "log", "proc": "sampler", "lines": []})
    client.offer({"t": "log", "proc": "agent", "lines": []})
    client.offer({"t": "heartbeat", "status": "running"})
    client.send_first({"t": "hello"})
    assert _types(_drain(client)) == ["hello", "log", "heartbeat"]


def test_a_session_ending_is_sent_without_a_reset(conn) -> None:
    sid = _session(conn, "a")
    _state(conn, sid, "own_car", 1, speed_kph=200)
    poller = LivePoller(clock=Clock())
    poller.poll(conn)
    conn.execute("UPDATE sessions SET ended_at = 50 WHERE id = ?", (sid,))
    conn.commit()
    messages = poller.poll(conn)
    assert _types(messages) == ["session_info"]
    assert messages[0]["session"]["ended_at"] == 50
    assert poller.poll(conn) == []  # sent once
    client = LiveClient()
    client.topics = {"state"}
    client.offer({"t": "state", "sid": sid, "domains": {"own_car": {}}})
    client.offer(messages[0])  # unlike a session reset, held state is kept
    assert [m["t"] for m in asyncio.run(client.next_batch())] == ["session_info", "state"]


def test_agent_status_and_decisions_reach_the_agent_topic(conn) -> None:
    from racing.app.harness.repositories.agent_state import SqliteAgentStateRepository
    from racing.gui.live import snapshot

    sid = _session(conn, "a")
    agent = SqliteAgentStateRepository(conn)
    poller = LivePoller(clock=Clock())
    poller.poll(conn)
    agent.set_status({"running": True}, 10.0)
    agent.add_decision(session_id=sid, event_id=1, event_type="yellow_flag", lap=1, created_at=10.0,
                       action="speak_fixed", reason="fixed_callout")
    messages = poller.poll(conn)
    assert _types(messages) == ["agent_status", "decision"]
    assert messages[1]["decision"]["reason"] == "fixed_callout"
    assert poller.poll(conn) == []  # the same status is not sent again
    client = LiveClient()
    assert not client.wants(messages[0])
    client.topics = {"agent"}
    assert client.wants(messages[0]) and client.wants(messages[1])
    snap = snapshot(conn)
    assert snap["agent_status"]["running"] is True and len(snap["decisions"]) == 1
