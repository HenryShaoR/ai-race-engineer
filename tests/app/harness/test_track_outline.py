"""A track outline from the player's fastest clean lap; laps through the pits or with holes are skipped."""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

import pytest

from racing.app.harness.repositories.track_outline import covers_lap, resample, track_outline
from racing.common.db import apply_migrations, connect_db

LENGTH = 1000.0


def _circle(d: float) -> tuple[float, float]:
    angle = d / LENGTH * 2 * math.pi
    return round(100 * math.cos(angle), 3), round(100 * math.sin(angle), 3)


def _lap(conn: sqlite3.Connection, sid: int, lap: int, time_ms: int, *, valid: bool = True, pits: bool = False,
         hole: bool = False) -> None:
    conn.execute("INSERT INTO laps (session_id, driver_car_index, lap_number, lap_time_ms, is_valid, recorded_at) "
                 "VALUES (?, 0, ?, ?, ?, 0)", (sid, lap, time_ms, int(valid)))
    for d in range(0, int(LENGTH) + 1, 20):
        if hole and 300 < d < 500:
            continue
        x, z = _circle(d)
        conn.execute("INSERT INTO traces (session_id, lap_number, recorded_at, lap_distance_m, status, world_x, world_z) "
                     "VALUES (?, ?, 0, ?, ?, ?, ?)", (sid, lap, float(d), 2 if pits and d == 500 else 0, x, z))


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db = connect_db(tmp_path / "t.db")
    apply_migrations(db)
    for sid, game in ((1, "f1_25"), (2, "f1_25"), (3, "acc")):
        db.execute("INSERT INTO sessions (id, session_uid, game_id, track, session_type, started_at, capabilities) "
                   "VALUES (?, ?, ?, 'Monza', 'race', 0, '{}')", (sid, f"u{sid}", game))
        db.execute("INSERT INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (?, 'session', ?, 0, ?)",
                   (sid, json.dumps({"track_length_m": LENGTH}), sid))
    db.commit()
    return db


def test_the_fastest_clean_lap_at_the_track_is_used(conn: sqlite3.Connection) -> None:
    _lap(conn, 1, 2, 80_000, pits=True)  # fastest, but through the pits
    _lap(conn, 1, 3, 81_000, valid=False)
    _lap(conn, 2, 4, 82_000, hole=True)  # a 200 m hole in the trace
    _lap(conn, 2, 5, 83_000)
    _lap(conn, 3, 1, 70_000)  # another game's Monza
    outline = track_outline(conn, "f1_25", "Monza")
    assert outline is not None and (outline["session_id"], outline["lap_number"]) == (2, 5)
    assert len(outline["points"]) == 201  # every 5 m, both ends included
    assert outline["points"][50] == pytest.approx(list(_circle(250.0)), abs=1.0)
    assert track_outline(conn, "f1_25", "Spa") is None


def test_resampling_interpolates_between_trace_points() -> None:
    points = [(0.0, 0.0, 0.0), (10.0, 10.0, -20.0), (20.0, 20.0, -40.0)]
    assert resample(points, 20.0, step_m=5.0) == [[0.0, 0.0], [5.0, -10.0], [10.0, -20.0], [15.0, -30.0], [20.0, -40.0]]


def test_a_lap_must_reach_both_ends_without_holes() -> None:
    full = [(float(d), 0.0, 0.0) for d in range(0, 1001, 20)]
    assert covers_lap(full, LENGTH)
    assert not covers_lap([p for p in full if p[0] > 200], LENGTH)  # starts late
    assert not covers_lap([p for p in full if not 300 < p[0] < 500], LENGTH)
    assert not covers_lap(full[:5], LENGTH)
