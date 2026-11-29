"""SQLite implementations of RaceRepository and SubscriptionRepository."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Mapping, Sequence

from racing.app.harness.records import ConversationTurnRecord, EventRecord
from racing.app.harness.repositories.base import (
    ConversationRepository,
    DomainSnapshot,
    HeartbeatRecord,
    LapProfile,
    LapRecord,
    PitStopRecord,
    RaceRepository,
    SampleRecord,
    SessionRecord,
    SubscriptionRecord,
    SubscriptionRepository,
)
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
from racing.common.events.catalog import EVENT_CATALOG

_DOMAIN_MODELS: dict[DomainName, type[Any]] = {
    DomainName.SESSION: SessionState,
    DomainName.STANDINGS: StandingsState,
    DomainName.OWN_CAR: OwnCarState,
    DomainName.FUEL: FuelState,
    DomainName.TYRES: TyresState,
    DomainName.WEATHER: WeatherState,
    DomainName.FLAGS: FlagsState,
}


def _parse_capabilities(raw_json: str | None) -> dict[str, Provenance]:
    if not raw_json:
        return {}
    parsed = json.loads(raw_json)
    if not isinstance(parsed, dict):
        return {}
    result: dict[str, Provenance] = {}
    for field_path, val in parsed.items():
        try:
            result[str(field_path)] = Provenance(val)
        except ValueError:
            result[str(field_path)] = Provenance.UNAVAILABLE
    return result


def _parse_session_type(raw_val: str | None) -> SessionType:
    if not raw_val:
        return SessionType.UNKNOWN
    try:
        return SessionType(raw_val)
    except ValueError:
        return SessionType.UNKNOWN


def _row_to_session(row: sqlite3.Row) -> SessionRecord:
    return SessionRecord(
        id=int(row["id"]),
        session_uid=row["session_uid"],
        game_id=str(row["game_id"]),
        track=row["track"],
        session_type=_parse_session_type(row["session_type"]),
        started_at=float(row["started_at"]),
        ended_at=float(row["ended_at"]) if row["ended_at"] is not None else None,
        capabilities=_parse_capabilities(row["capabilities"]),
    )


def _row_to_event(row: sqlite3.Row) -> EventRecord:
    ev_type = str(row["type"])
    spec = EVENT_CATALOG.get(ev_type)
    payload_raw = row["payload"]
    payload = json.loads(payload_raw) if payload_raw else {}
    return EventRecord(
        id=int(row["id"]),
        session_id=int(row["session_id"]),
        type=ev_type,
        priority=int(row["priority"]),
        lap=int(row["lap"]) if row["lap"] is not None else None,
        created_at=float(row["created_at"]),
        valid_until=float(row["valid_until"]) if row["valid_until"] is not None else None,
        dedupe_key=row["dedupe_key"],
        payload=payload if isinstance(payload, dict) else {},
        critical=spec.critical if spec is not None else False,
    )


def _row_to_sample(row: sqlite3.Row) -> SampleRecord:
    payload = json.loads(row["payload"]) if row["payload"] else {}
    return SampleRecord(
        id=int(row["id"]),
        session_id=int(row["session_id"]),
        lap_number=int(row["lap_number"]) if row["lap_number"] is not None else None,
        sector=int(row["sector"]) if row["sector"] is not None else None,
        recorded_at=float(row["recorded_at"]),
        game_time_s=(
            float(row["game_time_s"]) if row["game_time_s"] is not None else None
        ),
        own_car=(
            OwnCarState.from_dict(payload["own_car"])
            if isinstance(payload.get("own_car"), dict)
            else None
        ),
        fuel=(
            FuelState.from_dict(payload["fuel"])
            if isinstance(payload.get("fuel"), dict)
            else None
        ),
        tyres=(
            TyresState.from_dict(payload["tyres"])
            if isinstance(payload.get("tyres"), dict)
            else None
        ),
        weather=(
            WeatherState.from_dict(payload["weather"])
            if isinstance(payload.get("weather"), dict)
            else None
        ),
        flags=(
            FlagsState.from_dict(payload["flags"])
            if isinstance(payload.get("flags"), dict)
            else None
        ),
    )


def _row_to_snapshot(row: sqlite3.Row) -> DomainSnapshot:
    domain = DomainName(str(row["domain"]))
    model_cls = _DOMAIN_MODELS[domain]
    payload = json.loads(row["payload"])
    return DomainSnapshot(
        session_id=int(row["session_id"]),
        domain=domain,
        state=model_cls.from_dict(payload),
        updated_at=float(row["updated_at"]),
        seq=int(row["seq"]),
    )


class SqliteRaceRepository(RaceRepository):
    """Read-only SQLite repository over sampler-owned tables."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _resolve_session_id(self, session_id: int | None) -> int | None:
        if session_id is not None:
            return int(session_id)
        sess = self.active_session()
        return sess.id if sess is not None else None

    def active_session(self) -> SessionRecord | None:
        row = self._conn.execute(
            "SELECT * FROM sessions ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return _row_to_session(row) if row is not None else None

    def get_session(self, session_id: int) -> SessionRecord | None:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE id = ?",
            (int(session_id),),
        ).fetchone()
        return _row_to_session(row) if row is not None else None

    def heartbeat(self) -> HeartbeatRecord | None:
        row = self._conn.execute(
            "SELECT updated_at, game_id, status FROM heartbeat WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        return HeartbeatRecord(
            updated_at=float(row["updated_at"]),
            game_id=row["game_id"],
            status=str(row["status"]),
        )

    def current(
        self,
        domain: DomainName | str,
        session_id: int | None = None,
    ) -> DomainSnapshot | None:
        resolved_id = self._resolve_session_id(session_id)
        if resolved_id is None:
            return None
        domain_name = domain.value if isinstance(domain, DomainName) else DomainName(domain).value
        row = self._conn.execute(
            """
            SELECT session_id, domain, payload, updated_at, seq
            FROM current_state
            WHERE session_id = ? AND domain = ?
            """,
            (resolved_id, domain_name),
        ).fetchone()
        return _row_to_snapshot(row) if row is not None else None

    def current_all(self, session_id: int | None = None) -> dict[DomainName, DomainSnapshot]:
        resolved_id = self._resolve_session_id(session_id)
        if resolved_id is None:
            return {}
        rows = self._conn.execute(
            """
            SELECT session_id, domain, payload, updated_at, seq
            FROM current_state
            WHERE session_id = ?
            """,
            (resolved_id,),
        ).fetchall()
        snapshots: dict[DomainName, DomainSnapshot] = {}
        for row in rows:
            snap = _row_to_snapshot(row)
            snapshots[snap.domain] = snap
        return snapshots

    def laps(
        self,
        n: int | None = 10,
        *,
        session_id: int | None = None,
        driver_car_index: int | None = None,
    ) -> list[LapRecord]:
        resolved_id = self._resolve_session_id(session_id)
        if resolved_id is None or (n is not None and n <= 0):
            return []
        where = ["session_id = ?"]
        params: list[Any] = [resolved_id]
        if driver_car_index is not None:
            where.append("driver_car_index = ?")
            params.append(int(driver_car_index))
        order_clause = "ORDER BY lap_number ASC, id ASC" if n is None else "ORDER BY lap_number DESC, id DESC LIMIT ?"
        if n is not None:
            params.append(int(n))
        rows = self._conn.execute(
            f"""
            SELECT session_id, lap_number, driver_car_index, lap_time_ms,
                   sector1_ms, sector2_ms, sector3_ms, compound,
                   fuel_start_kg, fuel_end_kg, is_valid, recorded_at, completed_game_time_s,
                   position_start, position_end
            FROM laps
            WHERE {' AND '.join(where)}
            {order_clause}
            """,
            params,
        ).fetchall()
        records = [
            LapRecord(
                session_id=int(row["session_id"]),
                lap_number=int(row["lap_number"]),
                driver_car_index=int(row["driver_car_index"]),
                lap_time_ms=int(row["lap_time_ms"]) if row["lap_time_ms"] is not None else None,
                sector1_ms=int(row["sector1_ms"]) if row["sector1_ms"] is not None else None,
                sector2_ms=int(row["sector2_ms"]) if row["sector2_ms"] is not None else None,
                sector3_ms=int(row["sector3_ms"]) if row["sector3_ms"] is not None else None,
                compound=row["compound"],
                fuel_start_kg=(
                    float(row["fuel_start_kg"]) if row["fuel_start_kg"] is not None else None
                ),
                fuel_end_kg=float(row["fuel_end_kg"]) if row["fuel_end_kg"] is not None else None,
                is_valid=bool(row["is_valid"]),
                recorded_at=float(row["recorded_at"]),
                completed_game_time_s=(
                    float(row["completed_game_time_s"])
                    if row["completed_game_time_s"] is not None
                    else None
                ),
                position_start=(
                    int(row["position_start"]) if row["position_start"] is not None else None
                ),
                position_end=(
                    int(row["position_end"]) if row["position_end"] is not None else None
                ),
            )
            for row in rows
        ]
        if n is not None:
            records.reverse()
        return records

    def samples(
        self,
        limit: int = 200,
        *,
        session_id: int | None = None,
    ) -> list[SampleRecord]:
        resolved_id = self._resolve_session_id(session_id)
        if resolved_id is None or limit <= 0:
            return []
        rows = self._conn.execute(
            """
            SELECT id, session_id, lap_number, sector, recorded_at, game_time_s, payload
            FROM samples
            WHERE session_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (resolved_id, int(limit)),
        ).fetchall()
        records = [_row_to_sample(row) for row in rows]
        records.reverse()
        return records

    def lap_boundary_samples(
        self,
        session_id: int | None = None,
    ) -> list[SampleRecord]:
        resolved_id = self._resolve_session_id(session_id)
        if resolved_id is None:
            return []
        rows = self._conn.execute(
            """
            SELECT id, session_id, lap_number, sector, recorded_at, game_time_s, payload
            FROM samples
            WHERE session_id = ?
              AND id IN (
                  SELECT MIN(id) FROM samples
                  WHERE session_id = ? AND lap_number IS NOT NULL
                  GROUP BY lap_number
                  UNION
                  SELECT MAX(id) FROM samples
                  WHERE session_id = ? AND lap_number IS NOT NULL
                  GROUP BY lap_number
                  UNION
                  SELECT MAX(id) FROM samples WHERE session_id = ?
              )
            ORDER BY id ASC
            """,
            (resolved_id, resolved_id, resolved_id, resolved_id),
        ).fetchall()
        return [_row_to_sample(row) for row in rows]

    def latest_event_id(self) -> int:
        row = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM events").fetchone()
        return int(row["max_id"]) if row is not None else 0

    def events_since(
        self,
        cursor: int,
        *,
        session_id: int | None = None,
        limit: int = 500,
    ) -> list[EventRecord]:
        where = ["id > ?"]
        params: list[Any] = [int(cursor)]
        if session_id is not None:
            where.append("session_id = ?")
            params.append(int(session_id))
        params.append(int(limit))
        rows = self._conn.execute(
            f"""
            SELECT id, session_id, type, priority, lap, created_at, valid_until, dedupe_key, payload
            FROM events
            WHERE {' AND '.join(where)}
            ORDER BY id ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [_row_to_event(row) for row in rows]

    def recent_events(
        self,
        n: int = 20,
        *,
        types: Sequence[str] | None = None,
        since_lap: int | None = None,
        session_id: int | None = None,
    ) -> list[EventRecord]:
        resolved_id = self._resolve_session_id(session_id)
        if resolved_id is None or n <= 0:
            return []
        where = ["session_id = ?"]
        params: list[Any] = [resolved_id]
        if types:
            placeholders = ",".join("?" for _ in types)
            where.append(f"type IN ({placeholders})")
            params.extend(str(t) for t in types)
        if since_lap is not None:
            where.append("lap >= ?")
            params.append(int(since_lap))
        params.append(int(n))
        rows = self._conn.execute(
            f"""
            SELECT id, session_id, type, priority, lap, created_at, valid_until, dedupe_key, payload
            FROM events
            WHERE {' AND '.join(where)}
            ORDER BY id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        records = [_row_to_event(row) for row in rows]
        records.reverse()
        return records

    def capabilities(self, session_id: int | None = None) -> dict[str, Provenance]:
        sess = (
            self.get_session(session_id)
            if session_id is not None
            else self.active_session()
        )
        return dict(sess.capabilities) if sess is not None else {}

    def pit_stops(self, session_id: int) -> list[PitStopRecord]:
        rows = self._conn.execute(
            """
            SELECT car_index, is_player, lap, entered_at, exited_at, entry_distance_m, exit_distance_m, stationary_s
            FROM pit_stops WHERE session_id = ? ORDER BY exited_at, id
            """,
            (int(session_id),),
        ).fetchall()
        return [
            PitStopRecord(
                car_index=int(r["car_index"]), is_player=bool(r["is_player"]), lap=r["lap"],
                entered_at=float(r["entered_at"]), exited_at=float(r["exited_at"]),
                entry_distance_m=r["entry_distance_m"], exit_distance_m=r["exit_distance_m"],
                stationary_s=r["stationary_s"],
            )
            for r in rows
        ]

    def reference_lap_profile(self, session_id: int) -> LapProfile | None:
        # Fastest valid laps first; the first one with a usable trace and no pit visit wins.
        laps = self._conn.execute(
            """
            SELECT lap_number, lap_time_ms FROM laps
            WHERE session_id = ? AND is_valid = 1 AND lap_time_ms > 0 ORDER BY lap_time_ms LIMIT 5
            """,
            (int(session_id),),
        ).fetchall()
        for lap in laps:
            rows = self._conn.execute(
                """
                SELECT recorded_at, lap_distance_m, status FROM traces
                WHERE session_id = ? AND lap_number = ? AND lap_distance_m IS NOT NULL ORDER BY id
                """,
                (int(session_id), int(lap["lap_number"])),
            ).fetchall()
            if len(rows) < 20 or any(int(r["status"]) & 2 for r in rows):  # 2 = in the pits
                continue
            start = float(rows[0]["recorded_at"])
            points = sorted({float(r["lap_distance_m"]): float(r["recorded_at"]) - start for r in rows}.items())
            return LapProfile(
                lap_number=int(lap["lap_number"]), lap_time_s=float(lap["lap_time_ms"]) / 1000.0,
                distance_m=tuple(d for d, _ in points), time_s=tuple(t for _, t in points),
            )
        return None


class SqliteSubscriptionRepository(SubscriptionRepository):
    """SQLite persistence for app-owned event subscriptions."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def list_for_session(self, session_id: int) -> dict[str, SubscriptionRecord]:
        rows = self._conn.execute(
            """
            SELECT session_id, event_type, subscribed, params, muted_until_lap
            FROM subscriptions
            WHERE session_id = ?
            """,
            (int(session_id),),
        ).fetchall()
        result: dict[str, SubscriptionRecord] = {}
        for row in rows:
            raw_params = row["params"]
            parsed_params = json.loads(raw_params) if raw_params else {}
            result[str(row["event_type"])] = SubscriptionRecord(
                session_id=int(row["session_id"]),
                event_type=str(row["event_type"]),
                subscribed=bool(row["subscribed"]),
                params=parsed_params if isinstance(parsed_params, dict) else {},
                muted_until_lap=(
                    int(row["muted_until_lap"])
                    if row["muted_until_lap"] is not None
                    else None
                ),
            )
        return result

    def upsert(
        self,
        session_id: int,
        event_type: str,
        *,
        subscribed: bool,
        muted_until_lap: int | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> None:
        params_json = (
            json.dumps(dict(params), separators=(",", ":"))
            if params is not None
            else None
        )
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO subscriptions (session_id, event_type, subscribed, params, muted_until_lap)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (session_id, event_type) DO UPDATE SET
                    subscribed      = excluded.subscribed,
                    params          = COALESCE(excluded.params, subscriptions.params),
                    muted_until_lap = excluded.muted_until_lap
                """,
                (
                    int(session_id),
                    str(event_type),
                    1 if subscribed else 0,
                    params_json,
                    muted_until_lap,
                ),
            )

    def upsert_many(
        self,
        session_id: int,
        rows: Iterable[SubscriptionRecord],
        *,
        overwrite: bool = False,
    ) -> None:
        items = list(rows)
        if not items:
            return
        sql = (
            """
            INSERT INTO subscriptions (session_id, event_type, subscribed, params, muted_until_lap)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (session_id, event_type) DO UPDATE SET
                subscribed      = excluded.subscribed,
                params          = excluded.params,
                muted_until_lap = excluded.muted_until_lap
            """
            if overwrite
            else """
            INSERT OR IGNORE INTO subscriptions (session_id, event_type, subscribed, params, muted_until_lap)
            VALUES (?, ?, ?, ?, ?)
            """
        )
        with self._conn:
            for item in items:
                params_json = json.dumps(item.params, separators=(",", ":"))
                self._conn.execute(
                    sql,
                    (
                        int(session_id),
                        item.event_type,
                        1 if item.subscribed else 0,
                        params_json,
                        item.muted_until_lap,
                    ),
                )


def _row_to_conversation_turn(row: sqlite3.Row) -> ConversationTurnRecord:
    raw_tools = row["tool_calls"]
    parsed_tools = json.loads(raw_tools) if raw_tools else []
    raw_latency = row["latency_ms"]
    parsed_latency = json.loads(raw_latency) if raw_latency else {}
    return ConversationTurnRecord(
        id=int(row["id"]),
        session_id=int(row["session_id"]) if row["session_id"] is not None else None,
        created_at=float(row["created_at"]),
        lap=int(row["lap"]) if row["lap"] is not None else None,
        turn_kind=str(row["turn_kind"]),
        provider=row["provider"],
        model=row["model"],
        text_in=row["text_in"],
        text_out=row["text_out"],
        tool_calls=parsed_tools if isinstance(parsed_tools, list) else [],
        cancelled=bool(row["cancelled"]),
        latency_ms=parsed_latency if isinstance(parsed_latency, dict) else {},
    )


class SqliteConversationRepository(ConversationRepository):
    """SQLite persistence for driver/engineer radio conversation turns."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def append(self, record: ConversationTurnRecord) -> int:
        tools_json = json.dumps(record.tool_calls, separators=(",", ":"))
        latency_json = json.dumps(record.latency_ms, separators=(",", ":"))
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO conversation_turns (
                    session_id, created_at, lap, turn_kind, provider, model,
                    text_in, text_out, tool_calls, cancelled, latency_ms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.session_id,
                    float(record.created_at),
                    record.lap,
                    str(record.turn_kind),
                    record.provider,
                    record.model,
                    record.text_in,
                    record.text_out,
                    tools_json,
                    1 if record.cancelled else 0,
                    latency_json,
                ),
            )
            return int(cur.lastrowid)

    def list_recent(
        self,
        limit: int = 50,
        *,
        session_id: int | None = None,
    ) -> list[ConversationTurnRecord]:
        lim = max(1, int(limit))
        if session_id is not None:
            rows = self._conn.execute(
                """
                SELECT * FROM conversation_turns
                WHERE session_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (int(session_id), lim),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM conversation_turns
                ORDER BY id DESC LIMIT ?
                """,
                (lim,),
            ).fetchall()
        rows.reverse()
        return [_row_to_conversation_turn(row) for row in rows]
