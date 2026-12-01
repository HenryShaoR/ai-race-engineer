"""Fixtures for the GUI: a race database built from a synthetic recording, and app settings."""

from __future__ import annotations

from pathlib import Path

import pytest

from racing.gui.settings import GuiSettings
from tests.support.f1 import build_f1_replay_fixture, replay_f1_into


@pytest.fixture
def recording(tmp_path: Path) -> Path:
    rec_dir = tmp_path / "recordings"
    rec_dir.mkdir()
    rec = rec_dir / "synthetic_f1.rec"
    build_f1_replay_fixture(rec)
    return rec


@pytest.fixture
def race_db(tmp_path: Path, recording: Path) -> Path:
    db = tmp_path / "race.db"
    replay_f1_into(db, recording)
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
