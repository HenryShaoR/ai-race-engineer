"""Replays that a live agent (or the GUI) can follow: wall-clock timestamps, paced ticks, --db."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from unittest import mock

import pytest

from racing.cli.harness import main as harness_cli
from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.replay import ReplayBuffer
from racing.sampler.main import main as sampler_main
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler
from tests.support.f1 import _build_f1_replay_fixture

WALL = 1_700_000_000.0


def test_wall_clock_shifts_the_first_record_to_now_and_keeps_durations(tmp_path: Path) -> None:
    rec = tmp_path / "f1.rec"
    last_ts = _build_f1_replay_fixture(rec)  # records from t=1.0 to t=10.0
    buf = ReplayBuffer(rec, speed=0.0, wall_clock=True, wall_time=lambda: WALL)
    with buf:
        buf.step_burst()
        assert buf.last_timestamp_s == WALL
        while buf.step_burst():
            pass
        assert buf.last_timestamp_s == WALL + (last_ts - 1.0)


def test_without_wall_clock_timestamps_stay_recording_relative(tmp_path: Path) -> None:
    rec = tmp_path / "f1.rec"
    _build_f1_replay_fixture(rec)
    with ReplayBuffer(rec, speed=0.0) as buf:
        buf.step_burst()
        assert buf.last_timestamp_s == 1.0


def test_recorded_time_puts_records_at_when_they_were_recorded(tmp_path: Path) -> None:
    rec = tmp_path / "f1.rec"
    _build_f1_replay_fixture(rec)
    with ReplayBuffer(rec, speed=0.0, recorded_time=True) as buf:
        buf.step_burst()
        assert buf.header is not None
        assert buf.last_timestamp_s == buf.header.created_at + 1.0  # the first record is 1 s into the capture
    with pytest.raises(ValueError):
        ReplayBuffer(rec, wall_clock=True, recorded_time=True)


def test_paced_replay_sleeps_between_ticks_instead_of_spinning(tmp_path: Path) -> None:
    rec = tmp_path / "f1.rec"
    _build_f1_replay_fixture(rec)  # 9 s of recording: 0.18 s at speed 50
    conn = connect_db(":memory:")
    apply_migrations(conn)
    buf = ReplayBuffer(rec, speed=50.0)
    sampler = Sampler(buffer=buf, decoder=default_registry().get("f1").decoder(), conn=conn,
                      clock=lambda: buf.last_timestamp_s)
    ticks = sampler.run_replay(period_s=0.05)
    assert buf.finished
    assert ticks < 20  # an unpaced loop ticks hundreds of times in 0.18 s
    conn.close()


@pytest.fixture
def isolated_config(tmp_path: Path):
    """Point the CLIs at an empty temp config instead of the repository's config.yaml."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("sampler:\n  game_id: f1\n", encoding="utf-8")
    with mock.patch("racing.common.config.CONFIG_PATH", cfg_path):
        yield cfg_path


def test_sampler_cli_replays_into_the_given_db_with_wall_clock_timestamps(tmp_path: Path, isolated_config) -> None:
    rec = tmp_path / "f1.rec"
    _build_f1_replay_fixture(rec)
    db = tmp_path / "replay.db"
    before = time.time()
    assert sampler_main(["--replay", str(rec), "--db", str(db), "--wall-clock"]) == 0

    conn = sqlite3.connect(db)
    started_at, ended_at = conn.execute("SELECT started_at, ended_at FROM sessions").fetchone()
    status, hb_at = conn.execute("SELECT status, updated_at FROM heartbeat WHERE id = 1").fetchone()
    event_times = [row[0] for row in conn.execute("SELECT created_at FROM events")]
    conn.close()

    assert before - 1 <= started_at <= time.time() + 1
    assert ended_at is not None and ended_at >= started_at
    assert status == "stopped" and hb_at >= started_at
    assert event_times and min(event_times) >= started_at


def test_harness_cli_uses_the_given_db(tmp_path: Path, isolated_config, capsys) -> None:
    db = tmp_path / "other.db"
    assert harness_cli(["--db", str(db), "--json", "tools"]) == 0
    assert db.exists()
    assert json.loads(capsys.readouterr().out)

    with pytest.raises(SystemExit):
        harness_cli(["--db", str(db), "--replay", str(tmp_path / "x.rec"), "tools"])


def test_new_sessions_never_continue_an_earlier_replay_of_the_same_recording(tmp_path: Path, isolated_config) -> None:
    rec = tmp_path / "f1.rec"
    _build_f1_replay_fixture(rec)
    db = tmp_path / "replay.db"
    assert sampler_main(["--replay", str(rec), "--db", str(db), "--wall-clock"]) == 0
    assert sampler_main(["--replay", str(rec), "--db", str(db), "--recorded-time", "--new-sessions"]) == 0
    conn = sqlite3.connect(db)
    sessions = conn.execute("SELECT id, session_uid FROM sessions ORDER BY id").fetchall()
    per_session = conn.execute("SELECT session_id, COUNT(*) FROM samples GROUP BY session_id ORDER BY session_id").fetchall()
    conn.close()
    assert len(sessions) == 2 and sessions[0][1] == sessions[1][1]  # same uid, kept apart
    assert per_session[0][1] == per_session[1][1]  # the first replay's samples were not added to


def test_sampler_cli_imports_a_recording_at_its_recorded_time(tmp_path: Path, isolated_config) -> None:
    rec = tmp_path / "f1.rec"
    _build_f1_replay_fixture(rec)
    db = tmp_path / "replay.db"
    assert sampler_main(["--replay", str(rec), "--db", str(db), "--recorded-time"]) == 0
    with ReplayBuffer(rec) as buf:
        recorded = buf.header.created_at
    conn = sqlite3.connect(db)
    started_at, ended_at = conn.execute("SELECT started_at, ended_at FROM sessions").fetchone()
    conn.close()
    assert recorded <= started_at <= ended_at <= recorded + 15  # not the time it was imported
