"""Read-only queries for browsing sessions and following the database live (the GUI's reads).

Rows come back as plain dicts (JSON-ready) rather than domain records: the callers display
them, they do not reason over them. Domain payloads stay as the sampler wrote them.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import asdict, fields
from typing import Any, get_type_hints

from racing.app.harness.records import ConversationTurnRecord, EventRecord
from racing.app.harness.repositories.sqlite import SqliteRaceRepository, _row_to_conversation_turn
from racing.common.canonical import FuelState, OwnCarState, TyreCorner, TyresState, WeatherState


def _scalar_fields(cls: type) -> list[str]:
    """Names of a domain's number/bool fields (what a chart can plot)."""
    hints = get_type_hints(cls)
    plottable = {int, float, bool, int | None, float | None, bool | None}
    return [f.name for f in fields(cls) if hints[f.name] in plottable]


def _sample_fields() -> frozenset[str]:
    names = [f"own_car.{n}" for n in _scalar_fields(OwnCarState)]
    names += [f"fuel.{n}" for n in _scalar_fields(FuelState)]
    names += [f"weather.{n}" for n in _scalar_fields(WeatherState)]
    names += [f"tyres.{n}" for n in _scalar_fields(TyresState)]
    names += [f"tyres.{corner}.{n}" for corner in ("fl", "fr", "rl", "rr") for n in _scalar_fields(TyreCorner)]
    return frozenset(names)


#: Dotted sample payload paths that ``samples_columns`` accepts (plotted values only).
SAMPLE_FIELDS = _sample_fields()

#: The traces table's value columns (migration 005), in the order ``traces_columns`` returns them.
TRACE_COLUMNS = ("lap_distance_m", "speed_kph", "throttle_pct", "brake_pct", "steer_pct", "gear",
                 "ers_store_pct", "ers_deployed_j", "ers_mode", "status")


def _thinned(conn: sqlite3.Connection, table: str, select: str, where: str, params: list[Any],
             max_points: int) -> tuple[list[tuple[Any, ...]], int, int]:
    """Rows of ``table`` in id order, every stride-th one (plus the last) to stay within ``max_points``."""
    total = int(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0])
    stride = max(1, -(-total // max(2, int(max_points))))
    rows = conn.execute(
        f"""
        SELECT {select} FROM (
            SELECT *, ROW_NUMBER() OVER (ORDER BY id) - 1 AS rn FROM {table} WHERE {where}
        ) WHERE rn % ? = 0 OR rn = ? ORDER BY rn
        """,
        [*params, stride, total - 1],
    ).fetchall()
    return [tuple(row) for row in rows], total, stride

_SESSION_COLUMNS = "s.id, s.session_uid, s.game_id, s.track, s.session_type, s.started_at, s.ended_at"

_SESSION_SUMMARY = f"""
    SELECT {_SESSION_COLUMNS},
           (SELECT COUNT(*) FROM laps l WHERE l.session_id = s.id) AS lap_count,
           (SELECT MIN(l.lap_time_ms) FROM laps l
             WHERE l.session_id = s.id AND l.is_valid = 1 AND l.lap_time_ms > 0) AS best_lap_ms,
           (SELECT COUNT(*) FROM events e WHERE e.session_id = s.id) AS event_count,
           (SELECT COUNT(*) FROM conversation_turns c WHERE c.session_id = s.id) AS turn_count
    FROM sessions s
"""


def _session_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}



def _timeline_columns(rows: list[Any], names: Sequence[str]) -> dict[str, Any]:
    """Rows of (recorded_at, game_time_s, lap_number, *named fields) as one list per column."""
    columns = list(zip(*rows, strict=True)) if rows else [()] * (3 + len(names))
    recorded_at, game_time_s, lap, *fields = columns
    return {
        "recorded_at": list(recorded_at), "game_time_s": list(game_time_s), "lap": list(lap),
        "fields": {name: list(values) for name, values in zip(names, fields, strict=True)},
    }

class SqliteHistoryRepository:
    """Session listing and cursor-based reads over the sampler's and agent's tables."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._race = SqliteRaceRepository(conn)

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    # ------------------------------------------------------------------ sessions

    def list_sessions(
        self, limit: int = 50, offset: int = 0, *, game_id: str | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        """Newest first, with lap/event/turn counts and the best valid lap; plus the total count."""
        where, params = ("WHERE s.game_id = ?", [game_id]) if game_id else ("", [])
        rows = self._conn.execute(
            f"{_SESSION_SUMMARY} {where} ORDER BY s.id DESC LIMIT ? OFFSET ?",
            [*params, max(1, int(limit)), max(0, int(offset))],
        ).fetchall()
        total = self._conn.execute(f"SELECT COUNT(*) FROM sessions s {where}", params).fetchone()[0]
        return [_session_dict(row) for row in rows], int(total)

    def latest_session(self) -> dict[str, Any] | None:
        """The session the sampler writes to now (the newest one)."""
        row = self._conn.execute(f"SELECT {_SESSION_COLUMNS} FROM sessions s ORDER BY s.id DESC LIMIT 1").fetchone()
        return _session_dict(row) if row is not None else None

    def heartbeat(self) -> dict[str, Any] | None:
        hb = self._race.heartbeat()
        if hb is None:
            return None
        return {"status": hb.status, "game_id": hb.game_id, "updated_at": hb.updated_at}

    def session(self, session_id: int) -> dict[str, Any] | None:
        """One session's summary plus its capabilities and the last known session state."""
        row = self._conn.execute(f"{_SESSION_SUMMARY} WHERE s.id = ?", (int(session_id),)).fetchone()
        if row is None:
            return None
        out = _session_dict(row)
        caps = self._conn.execute("SELECT capabilities FROM sessions WHERE id = ?", (int(session_id),)).fetchone()[0]
        out["capabilities"] = json.loads(caps) if caps else {}
        state = self._conn.execute(
            "SELECT payload FROM current_state WHERE session_id = ? AND domain = 'session'", (int(session_id),)
        ).fetchone()
        out["state"] = json.loads(state[0]) if state else None
        return out

    def laps(self, session_id: int) -> list[dict[str, Any]]:
        return [asdict(lap) for lap in self._race.laps(None, session_id=session_id)]

    def samples_columns(
        self, session_id: int, names: Iterable[str], *, max_points: int = 2000, lap: int | None = None
    ) -> dict[str, Any]:
        """Sample values as columns, thinned by an even stride to at most ``max_points`` rows.

        The first and last rows are always kept. Unknown field names raise ValueError.
        """
        wanted = list(dict.fromkeys(names))
        unknown = [n for n in wanted if n not in SAMPLE_FIELDS]
        if unknown:
            raise ValueError(f"Unknown sample fields: {', '.join(unknown)}")
        where, params = "session_id = ?", [int(session_id)]
        if lap is not None:
            where, params = where + " AND lap_number = ?", [*params, int(lap)]
        extracts = "".join(f", json_extract(payload, '$.{n}')" for n in wanted)  # names are whitelisted
        rows, total, stride = _thinned(
            self._conn, "samples", f"recorded_at, game_time_s, lap_number{extracts}", where, params, max_points
        )
        return {**_timeline_columns(rows, wanted), "total": total, "stride": stride}

    def frames(self, session_id: int, start: float, end: float, limit: int = 1000) -> dict[str, Any]:
        """Samples as playback frames (every domain the sample holds) with ``start <= t < end``,
        plus the session's first and last sample times so a player can size its progress bar."""
        rows = self._conn.execute(
            "SELECT recorded_at, payload FROM samples WHERE session_id = ? AND recorded_at >= ? AND recorded_at < ? "
            "ORDER BY recorded_at LIMIT ?",
            (int(session_id), float(start), float(end), max(1, int(limit))),
        ).fetchall()
        first, last, count = self._conn.execute(
            "SELECT MIN(recorded_at), MAX(recorded_at), COUNT(*) FROM samples WHERE session_id = ?", (int(session_id),)
        ).fetchone()
        return {
            "frames": [{"t": recorded_at, "domains": json.loads(payload)} for recorded_at, payload in rows],
            "first": first, "last": last, "count": count,
        }

    def traces_columns(self, session_id: int, *, lap: int | None = None, max_points: int = 5000) -> dict[str, Any]:
        """The 10 Hz driving trace as columns (see ``TRACE_COLUMNS``), thinned like ``samples_columns``."""
        where, params = "session_id = ?", [int(session_id)]
        if lap is not None:
            where, params = where + " AND lap_number = ?", [*params, int(lap)]
        select = "recorded_at, game_time_s, lap_number, " + ", ".join(TRACE_COLUMNS)
        rows, total, stride = _thinned(self._conn, "traces", select, where, params, max_points)
        return {**_timeline_columns(rows, TRACE_COLUMNS), "total": total, "stride": stride}

    def conversation(self, session_id: int, limit: int = 5000) -> list[dict[str, Any]]:
        return [turn.to_dict() for turn in self.turns_since(0, session_id, limit=limit)]

    def timeline(self, session_id: int, limit: int = 5000, *, include_turns: bool = True) -> list[dict[str, Any]]:
        """Events and (unless ``include_turns`` is false) radio turns in time order, each tagged with its ``kind``."""
        events = [{"kind": "event", "at": ev.created_at, **ev.to_dict()}
                  for ev in self.events_since(0, session_id, limit=limit)]
        turns = (
            [{"kind": "turn", "at": turn["created_at"], **turn} for turn in self.conversation(session_id, limit)]
            if include_turns
            else []
        )
        return sorted(events + turns, key=lambda item: item["at"])[:limit]

    def delete_session(self, session_id: int) -> bool:
        """Delete a session and (by cascade) everything recorded in it; False when it does not exist."""
        with self._conn:
            cur = self._conn.execute("DELETE FROM sessions WHERE id = ?", (int(session_id),))
        return cur.rowcount > 0

    # ------------------------------------------------------------------ live state

    def max_seq(self, session_id: int) -> int:
        """Highest current_state seq for the session; -1 when it has none. Resets when the sampler restarts."""
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), -1) FROM current_state WHERE session_id = ?", (int(session_id),)
        ).fetchone()
        return int(row[0])

    def current_rows(self, session_id: int, after_seq: int = -1) -> list[dict[str, Any]]:
        """current_state rows with seq > after_seq, payloads decoded."""
        rows = self._conn.execute(
            "SELECT domain, payload, updated_at, seq FROM current_state WHERE session_id = ? AND seq > ?",
            (int(session_id), int(after_seq)),
        ).fetchall()
        return [
            {"domain": row["domain"], "payload": json.loads(row["payload"]),
             "updated_at": float(row["updated_at"]), "seq": int(row["seq"])}
            for row in rows
        ]

    # ------------------------------------------------------------------ cursors

    def tail_cursor(self, table: str, session_id: int, n: int) -> int:
        """An id cursor that makes ``*_since`` return the session's ``n`` most recent rows."""
        if table not in {"events", "conversation_turns"}:
            raise ValueError(f"Unsupported table for a cursor: {table}")
        row = self._conn.execute(
            f"SELECT MIN(id) FROM (SELECT id FROM {table} WHERE session_id = ? ORDER BY id DESC LIMIT ?)",
            (int(session_id), max(1, int(n))),
        ).fetchone()
        return int(row[0]) - 1 if row[0] is not None else self.max_id(table)

    def max_id(self, table: str) -> int:
        if table not in {"events", "conversation_turns"}:
            raise ValueError(f"Unsupported table for a cursor: {table}")
        return int(self._conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0])

    def events_since(self, cursor: int, session_id: int, limit: int = 200) -> list[EventRecord]:
        return self._race.events_since(cursor, session_id=session_id, limit=limit)

    def turns_since(self, cursor: int, session_id: int, limit: int = 200) -> list[ConversationTurnRecord]:
        rows = self._conn.execute(
            "SELECT * FROM conversation_turns WHERE id > ? AND session_id = ? ORDER BY id ASC LIMIT ?",
            (int(cursor), int(session_id), max(1, int(limit))),
        ).fetchall()
        return [_row_to_conversation_turn(row) for row in rows]
