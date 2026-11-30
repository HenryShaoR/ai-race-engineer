"""SqliteHistoryRepository: session listing and the cursors the GUI follows the database with."""

from __future__ import annotations

from pathlib import Path

import pytest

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


def test_session_detail_and_laps(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    repo = SqliteHistoryRepository(conn)
    sid = repo.latest_session()["id"]
    detail = repo.session(sid)
    assert detail is not None and detail["id"] == sid and detail["lap_count"] >= 3
    assert isinstance(detail["capabilities"], dict) and detail["state"]["game_id"]
    assert repo.session(sid + 100) is None
    laps = repo.laps(sid)
    assert [lap["lap_number"] for lap in laps] == sorted(lap["lap_number"] for lap in laps)
    assert {"lap_time_ms", "sector1_ms", "is_valid", "fuel_start_kg"} <= set(laps[0])


def test_samples_are_thinned_but_keep_both_ends(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    repo = SqliteHistoryRepository(conn)
    sid = repo.latest_session()["id"]
    full = repo.samples_columns(sid, ["own_car.speed_kph", "tyres.fl.wear_pct"], max_points=100000)
    assert full["stride"] == 1 and len(full["recorded_at"]) == full["total"] >= 8
    thin = repo.samples_columns(sid, ["own_car.speed_kph"], max_points=3)
    assert thin["stride"] > 1 and len(thin["recorded_at"]) <= 4  # every stride-th row plus the last one
    assert thin["recorded_at"][0] == full["recorded_at"][0] and thin["recorded_at"][-1] == full["recorded_at"][-1]
    assert len(thin["fields"]["own_car.speed_kph"]) == len(thin["recorded_at"])
    lap = full["lap"][-1]
    one_lap = repo.samples_columns(sid, ["own_car.speed_kph"], lap=lap)
    assert set(one_lap["lap"]) == {lap}


def test_samples_reject_unknown_fields(tmp_path: Path) -> None:
    repo = SqliteHistoryRepository(_db(tmp_path))
    with pytest.raises(ValueError, match="Unknown sample fields"):
        repo.samples_columns(1, ["own_car.speed_kph') FROM sessions --"])


def test_timeline_merges_events_and_turns_in_time_order(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    repo = SqliteHistoryRepository(conn)
    sid = repo.latest_session()["id"]
    events = repo.events_since(0, sid)
    middle = events[len(events) // 2].created_at
    SqliteConversationRepository(conn).append(ConversationTurnRecord(
        id=None, session_id=sid, created_at=middle, lap=2, turn_kind="driver", text_in="gap?", text_out="1.2"))
    items = repo.timeline(sid)
    assert [i["at"] for i in items] == sorted(i["at"] for i in items)
    assert {i["kind"] for i in items} == {"event", "turn"}
    assert repo.conversation(sid)[0]["text_in"] == "gap?"


def test_delete_session_cascades(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    repo = SqliteHistoryRepository(conn)
    first = repo.latest_session()["id"]
    SqliteConversationRepository(conn).append(ConversationTurnRecord(
        id=None, session_id=first, created_at=1.0, lap=1, turn_kind="driver", text_in="hi"))
    assert repo.delete_session(first)
    assert repo.session(first) is None and not repo.delete_session(first)
    for table in ("laps", "samples", "events", "conversation_turns", "current_state"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE session_id = ?", (first,)).fetchone()[0] == 0
    assert repo.list_sessions()[1] == 0


def test_traces_by_lap(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    repo = SqliteHistoryRepository(conn)
    sid = repo.latest_session()["id"]
    full = repo.traces_columns(sid)
    assert full["total"] > 0 and len(full["fields"]["throttle_pct"]) == full["total"]
    assert set(full["fields"]) >= {"lap_distance_m", "speed_kph", "brake_pct", "status", "ers_store_pct"}
    lap = full["lap"][0]
    assert set(repo.traces_columns(sid, lap=lap)["lap"]) == {lap}
    assert repo.traces_columns(sid, lap=999)["total"] == 0
