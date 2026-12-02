"""A synthetic session written straight into the database, for harness tests."""

from __future__ import annotations

import json

from racing.common.canonical import (
    DomainName,
    FlagsState,
    FuelState,
    OwnCarState,
    Provenance,
    SessionState,
    SessionType,
    StandingsState,
    TyresState,
    WeatherState,
)


def seed_synthetic_session(
    conn,
    *,
    session_uid: str = "syn-1",
    game_id: str = "acc",
    session_type: SessionType = SessionType.RACE,
    capabilities: dict[str, Provenance] | None = None,
    started_at: float = 100.0,
    updated_at: float = 120.0,
    heartbeat_status: str = "running",
    ended_at: float | None = None,
    standings: StandingsState | None = None,
    own_car: OwnCarState | None = None,
    fuel: FuelState | None = None,
    tyres: TyresState | None = None,
    flags: FlagsState | None = None,
    weather: WeatherState | None = None,
    session_state: SessionState | None = None,
) -> int:
    caps_json = json.dumps({k: v.value for k, v in (capabilities or {}).items()})
    with conn:
        cur = conn.execute(
            """
            INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, ended_at, capabilities)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_uid, game_id, "Spa", session_type.value, started_at, ended_at, caps_json),
        )
        session_id = int(cur.lastrowid)
        domain_map = {
            DomainName.SESSION: session_state or SessionState(
                game_id=game_id,
                session_uid=session_uid,
                session_type=session_type,
                track_name="Spa",
                total_laps=20,
                track_length_m=7004.0,
            ),
            DomainName.STANDINGS: standings,
            DomainName.OWN_CAR: own_car,
            DomainName.FUEL: fuel,
            DomainName.TYRES: tyres,
            DomainName.FLAGS: flags,
            DomainName.WEATHER: weather,
        }
        for domain, obj in domain_map.items():
            if obj is None:
                continue
            conn.execute(
                """
                INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, domain.value, json.dumps(obj.to_dict()), updated_at, 1),
            )
        conn.execute(
            """
            INSERT INTO heartbeat (id, updated_at, game_id, status)
            VALUES (1, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                updated_at = excluded.updated_at,
                game_id = excluded.game_id,
                status = excluded.status
            """,
            (updated_at, game_id, heartbeat_status),
        )
    return session_id
