"""Fixtures for the GUI: a race database built from a synthetic recording, and app settings."""

from __future__ import annotations

from pathlib import Path

import pytest

from racing.common.db import apply_migrations, connect_db
from racing.gui.settings import GuiSettings
from racing.sampler.buffers.replay import ReplayBuffer
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler
from tests.support.f1 import _build_f1_replay_fixture


def replay_into(db_path: Path, rec_path: Path) -> None:
    """Replay a recording into ``db_path`` the way the sampler process would."""
    conn = connect_db(db_path)
    apply_migrations(conn)
    buf = ReplayBuffer(rec_path, speed=0.0)
    sampler = Sampler(buffer=buf, decoder=default_registry().get("f1").decoder(), conn=conn,
                      clock=lambda: buf.last_timestamp_s)
    sampler.run_replay()
    sampler.close()
    conn.close()


@pytest.fixture
def recording(tmp_path: Path) -> Path:
    rec_dir = tmp_path / "recordings"
    rec_dir.mkdir()
    rec = rec_dir / "synthetic_f1.rec"
    _build_f1_replay_fixture(rec)
    return rec


@pytest.fixture
def race_db(tmp_path: Path, recording: Path) -> Path:
    db = tmp_path / "race.db"
    replay_into(db, recording)
    return db


@pytest.fixture
def settings(tmp_path: Path, race_db: Path, recording: Path) -> GuiSettings:
    # Children started by the GUI run in workdir and read its config.yaml, never the repository's.
    (tmp_path / "config.yaml").write_text("sampler:\n  game_id: f1\n", encoding="utf-8")
    return GuiSettings(
        workdir=tmp_path,
        live_db=race_db,
        replay_db=tmp_path / "replay.db",
        recordings_dir=recording.parent,
        static_dir=tmp_path / "no_static",
    )
