"""The agent's decisions, status and command queue, as the agent and the GUI see them."""

from __future__ import annotations

from pathlib import Path

import pytest

from racing.app.harness import EventRecord, LocalHarness
from racing.app.harness.repositories.agent_state import SqliteAgentStateRepository
from racing.common.db import apply_migrations, connect_db


@pytest.fixture
def repo(tmp_path: Path) -> SqliteAgentStateRepository:
    conn = connect_db(tmp_path / "t.db")
    apply_migrations(conn)
    with conn:
        conn.execute("INSERT INTO sessions (id, session_uid, game_id, session_type, started_at, capabilities) VALUES (1, 'u', 'f1', 'race', 0, '{}')")
    return SqliteAgentStateRepository(conn)


def test_decisions_are_read_back_in_order(repo: SqliteAgentStateRepository) -> None:
    for i, action in enumerate(("speak_fixed", "drop")):
        repo.add_decision(session_id=1, event_id=10 + i, event_type="yellow_flag", lap=2, created_at=5.0 + i,
                          action=action, reason="r")
    assert [d["action"] for d in repo.recent_decisions(1)] == ["speak_fixed", "drop"]
    first = repo.recent_decisions(1)[0]["id"]
    assert [d["event_id"] for d in repo.decisions_since(first, 1)] == [11]
    assert repo.max_decision_id() == first + 1


def test_status_is_one_row_that_is_replaced(repo: SqliteAgentStateRepository) -> None:
    assert repo.status() is None
    repo.set_status({"queued": 1}, 10.0)
    repo.set_status({"queued": 2}, 11.0)
    assert repo.status() == {"updated_at": 11.0, "queued": 2}


def test_commands_run_once_and_old_ones_expire(repo: SqliteAgentStateRepository) -> None:
    old = repo.enqueue_command("text_message", {"text": "box?"}, created_at=0.0)
    new = repo.enqueue_command("cancel_speech", {}, created_at=95.0)
    taken = repo.take_pending_commands(now=100.0)
    assert [c["id"] for c in taken] == [new] and taken[0]["status"] == "running"
    assert repo.take_pending_commands(now=100.0) == []  # not handed out twice
    assert repo.command(old)["status"] == "expired"
    repo.complete_command(new, ok=True, result={"reply": "copy"}, completed_at=101.0)
    assert repo.command(new)["status"] == "done" and repo.command(new)["result"] == {"reply": "copy"}
    with pytest.raises(ValueError):
        repo.enqueue_command("format_disk", {}, created_at=0.0)


def test_local_harness_records_decisions_for_the_events_session(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    conn = connect_db(db)
    apply_migrations(conn)
    with conn:
        conn.execute("INSERT INTO sessions (id, session_uid, game_id, session_type, started_at, capabilities) VALUES (3, 'u', 'f1', 'race', 0, '{}')")
    harness = LocalHarness.from_db(db, clock=lambda: 42.0)
    event = EventRecord(id=7, session_id=3, type="pit_entry", priority=2, lap=9, created_at=40.0)
    harness.record_decision(event, "inject_and_respond", "llm_proactive")
    harness.publish_status({"backend": "fake"})
    rows = SqliteAgentStateRepository(conn).recent_decisions(3)
    assert rows[0]["event_id"] == 7 and rows[0]["created_at"] == 42.0 and rows[0]["reason"] == "llm_proactive"
    status = SqliteAgentStateRepository(conn).status()
    assert status is not None and status["backend"] == "fake" and status["updated_at"] > 1e9  # wall time
    harness.close()


def test_a_turns_event_is_stored_and_read_back(tmp_path: Path) -> None:
    from racing.app.harness.records import ConversationTurnRecord

    harness = LocalHarness.from_db(tmp_path / "turns.db", clock=lambda: 1.0)
    harness.record_conversation_turn(ConversationTurnRecord(id=None, session_id=None, created_at=1.0, event_id=9))
    harness.record_conversation_turn(ConversationTurnRecord(id=None, session_id=None, created_at=2.0))
    assert [t.event_id for t in harness.recent_conversation()] == [9, None]
    harness.close()


def test_a_harness_pinned_to_a_past_session_answers_about_it(tmp_path: Path) -> None:
    conn = connect_db(tmp_path / "pinned.db")
    apply_migrations(conn)
    with conn:
        for sid, track in ((1, "Monza"), (2, "Spa")):
            conn.execute("INSERT INTO sessions (id, session_uid, game_id, track, session_type, started_at, capabilities) "
                         "VALUES (?, ?, 'f1', ?, 'race', 0, '{}')", (sid, f"u{sid}", track))
    assert LocalHarness.from_db(conn).active_session_id() == 2  # the newest
    pinned = LocalHarness.for_session(conn, 1)
    assert pinned.active_session_id() == 1
    assert pinned.services.capabilities is not None  # built like any harness
