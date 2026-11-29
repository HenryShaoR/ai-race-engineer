"""SqliteHistoryRepository: session listing and the cursors the GUI follows the database with."""

from __future__ import annotations

from pathlib import Path

from racing.app.harness.records import ConversationTurnRecord
from racing.app.harness.repositories import SqliteConversationRepository, SqliteHistoryRepository
from racing.common.db import apply_migrations, connect_db
from tests.gui.conftest import replay_into
from tests.support.f1 import _build_f1_replay_fixture


def _db(tmp_path: Path, sessions: int = 1):
    rec = tmp_path / "f1.rec"
    _build_f1_replay_fixture(rec)
    db = tmp_path / "race.db"
    for _ in range(sessions):
        replay_into(db, rec)
    conn = connect_db(db)
    apply_migrations(conn)
    return conn


def test_list_sessions_newest_first_with_counts(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    repo = SqliteHistoryRepository(conn)
    items, total = repo.list_sessions()
    assert total == 1
    (session,) = items
    assert session["game_id"] in {"f1", "f1_25"}
    assert session["lap_count"] >= 3
    assert session["best_lap_ms"] is not None and session["best_lap_ms"] > 0
    assert session["event_count"] > 0
    assert session["turn_count"] == 0
    assert repo.latest_session()["id"] == session["id"]
    assert repo.list_sessions(game_id="acc") == ([], 0)


def test_current_rows_and_seq(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    repo = SqliteHistoryRepository(conn)
    sid = repo.latest_session()["id"]
    rows = repo.current_rows(sid)
    assert {row["domain"] for row in rows} >= {"own_car", "fuel", "tyres", "standings"}
    top = repo.max_seq(sid)
    assert top == max(row["seq"] for row in rows)
    assert repo.current_rows(sid, after_seq=top) == []
    assert repo.max_seq(sid + 100) == -1


def test_cursors_return_the_most_recent_rows(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    repo = SqliteHistoryRepository(conn)
    sid = repo.latest_session()["id"]
    all_events = repo.events_since(0, sid)
    assert len(all_events) >= 3
    tail = repo.events_since(repo.tail_cursor("events", sid, 2), sid)
    assert [ev.id for ev in tail] == [ev.id for ev in all_events[-2:]]

    turns = SqliteConversationRepository(conn)
    for text in ("box this lap", "copy"):
        turns.append(ConversationTurnRecord(id=None, session_id=sid, created_at=1.0, lap=2, turn_kind="driver",
                                            text_in=text, text_out="ok"))
    assert [t.text_in for t in repo.turns_since(0, sid)] == ["box this lap", "copy"]
    assert repo.turns_since(repo.max_id("conversation_turns"), sid) == []
    # No turns yet in another session: the cursor sits at the end of the table.
    assert repo.tail_cursor("conversation_turns", sid + 1, 5) == repo.max_id("conversation_turns")
