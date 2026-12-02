"""A small race database (an F1 race at Suzuka) for agent tests, and events written into it."""

from __future__ import annotations

import json
from pathlib import Path

from racing.common.canonical import Provenance
from racing.common.db import apply_migrations, connect_db


def seed_race_db(db_path: Path, *, now_s: float = 100.0) -> int:
    conn = connect_db(db_path)
    try:
        apply_migrations(conn)
        caps = {
            "session.track_name": Provenance.NATIVE.value,
            "session.session_type": Provenance.NATIVE.value,
            "own_car.position": Provenance.NATIVE.value,
            "own_car.current_lap": Provenance.NATIVE.value,
            "standings.entries": Provenance.NATIVE.value,
            "flags.flag": Provenance.NATIVE.value,
            "weather.weather_condition": Provenance.NATIVE.value,
        }
        cur = conn.execute(
            "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
            "VALUES ('v4-race-1', 'f1', 'Suzuka', 'race', ?, ?)",
            (now_s - 50.0, json.dumps(caps)),
        )
        sid = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (?, ?, ?, ?, 1)",
            (
                sid,
                "session",
                json.dumps(
                    {
                        "game_id": "f1",
                        "session_uid": "v4-race-1",
                        "session_type": "race",
                        "track_name": "Suzuka",
                        "total_laps": 53,
                        "track_length_m": 5807.0,
                    }
                ),
                now_s,
            ),
        )
        conn.execute(
            "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (?, ?, ?, ?, 1)",
            (
                sid,
                "own_car",
                json.dumps({"position": 3, "current_lap": 14, "speed_kph": 288.0, "gear": 7}),
                now_s,
            ),
        )
        conn.execute(
            "INSERT INTO heartbeat (id, updated_at, game_id, status) VALUES (1, ?, 'f1', 'running')",
            (now_s,),
        )
        conn.commit()
        return sid
    finally:
        conn.close()


def insert_event(
    db_path: Path,
    sid: int,
    *,
    event_type: str,
    priority: int,
    lap: int,
    created_at: float,
    valid_until: float | None,
    payload: dict[str, object],
    critical: bool = False,
    dedupe_key: str | None = None,
) -> None:
    conn = connect_db(db_path)
    try:
        conn.execute(
            "INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, dedupe_key, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid,
                event_type,
                priority,
                lap,
                created_at,
                valid_until,
                dedupe_key,
                json.dumps(payload),
            ),
        )
        conn.commit()
    finally:
        conn.close()
