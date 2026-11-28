"""Incremental race-session SQLite simulator for testing harness tools over time."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from racing.app.harness import LocalHarness
from racing.common.db import apply_migrations, connect_db


def _update_standings_snapshot(
    standings_payload: dict[str, Any],
    own_car: dict[str, Any],
    sample_lap: int,
) -> dict[str, Any]:
    """Return a position-consistent copy of standings for a mid-race sample."""
    updated = json.loads(json.dumps(standings_payload))
    player_idx = updated.get("player_car_index")
    player_pos = own_car.get("position")
    entries: list[dict[str, Any]] = updated.get("entries", [])

    for entry in entries:
        entry["current_lap"] = sample_lap
        if entry.get("car_index") == player_idx:
            entry["position"] = player_pos
            entry["lap_distance_m"] = own_car.get("lap_distance_m")
            entry["last_lap_ms"] = own_car.get("last_lap_time_ms")

    if player_pos == 2:
        for entry in entries:
            if entry.get("car_index") == 0:
                entry["position"] = 1
                entry["gap_to_leader_s"] = 0.0
                entry["gap_to_car_ahead_s"] = 0.0
            elif entry.get("car_index") == player_idx:
                entry["position"] = 2
                entry["gap_to_leader_s"] = 1.85
                entry["gap_to_car_ahead_s"] = 1.85
            elif entry.get("position") == 3:
                entry["gap_to_leader_s"] = 4.25
                entry["gap_to_car_ahead_s"] = 2.40
    elif player_pos is not None and player_pos > 1:
        others = [e for e in entries if e.get("car_index") != player_idx]
        others.sort(key=lambda e: (e["position"], e["car_index"]))
        next_pos = 1
        for other in others:
            if next_pos == player_pos:
                next_pos += 1
            other["position"] = next_pos
            next_pos += 1
        entries.sort(key=lambda e: (e["position"], e["car_index"]))
        for idx, entry in enumerate(entries):
            entry["gap_to_leader_s"] = round(idx * 0.8, 3)
            entry["gap_to_car_ahead_s"] = 0.0 if idx == 0 else 0.8

    entries.sort(key=lambda e: (e["position"], e["car_index"]))
    return updated


class IncrementalDbSimulator:
    """Seeds a fresh SQLite DB incrementally from a recorded session DB."""

    def __init__(
        self,
        source_db: Path | str,
        target_db: Path | str = ":memory:",
        *,
        session_id: int | None = None,
        reset: bool = True,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self._source_path = Path(source_db)
        src = connect_db(self._source_path, read_only=True)
        try:
            if session_id is not None:
                sess = src.execute(
                    "SELECT * FROM sessions WHERE id = ?",
                    (int(session_id),),
                ).fetchone()
            else:
                sess = src.execute(
                    "SELECT * FROM sessions ORDER BY id DESC LIMIT 1"
                ).fetchone()
            if sess is None:
                raise ValueError(f"No session found in {self._source_path}")

            src_sid = int(sess["id"])
            self._session_row = dict(sess)
            self._samples = [
                dict(r)
                for r in src.execute(
                    """
                    SELECT lap_number, sector, recorded_at, game_time_s, payload
                    FROM samples
                    WHERE session_id = ?
                    ORDER BY recorded_at ASC, id ASC
                    """,
                    (src_sid,),
                ).fetchall()
            ]
            self._laps = [
                dict(r)
                for r in src.execute(
                    """
                    SELECT lap_number, driver_car_index, lap_time_ms, sector1_ms,
                           sector2_ms, sector3_ms, compound, fuel_start_kg, fuel_end_kg,
                           is_valid, recorded_at, completed_game_time_s
                    FROM laps
                    WHERE session_id = ?
                    ORDER BY recorded_at ASC, lap_number ASC
                    """,
                    (src_sid,),
                ).fetchall()
            ]
            self._events = [
                dict(r)
                for r in src.execute(
                    """
                    SELECT type, priority, lap, created_at, valid_until, dedupe_key, game_time_s, payload
                    FROM events
                    WHERE session_id = ?
                    ORDER BY created_at ASC, id ASC
                    """,
                    (src_sid,),
                ).fetchall()
            ]
            self._final_domains: dict[str, tuple[dict[str, Any], float, int]] = {
                str(r["domain"]): (
                    json.loads(r["payload"]),
                    float(r["updated_at"]),
                    int(r["seq"]),
                )
                for r in src.execute(
                    "SELECT domain, payload, updated_at, seq FROM current_state WHERE session_id = ?",
                    (src_sid,),
                ).fetchall()
            }
            hb = src.execute("SELECT updated_at, game_id, status FROM heartbeat WHERE id = 1").fetchone()
            self._final_heartbeat = dict(hb) if hb is not None else None
        finally:
            src.close()

        target_str = str(target_db)
        if target_str != ":memory:" and reset:
            target_path = Path(target_str)
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(f"{target_path}{suffix}")
                if candidate.exists():
                    candidate.unlink()

        self._conn = connect_db(target_db, busy_timeout_ms=busy_timeout_ms)
        apply_migrations(self._conn)

        self._now: float = 0.0
        self._session_started: bool = False
        self._session_ended: bool = False
        self._target_session_id: int | None = None
        self._sample_idx: int = 0
        self._lap_idx: int = 0
        self._event_idx: int = 0
        self._seq: int = 0

    @property
    def conn(self) -> sqlite3.Connection:
        """Return the active target SQLite connection."""
        return self._conn

    @property
    def session_id(self) -> int | None:
        """Return the seeded session primary key once started."""
        return self._target_session_id

    @property
    def session_meta(self) -> dict[str, Any]:
        """Return metadata from the source session row."""
        return dict(self._session_row)

    @property
    def sample_timestamps(self) -> list[float]:
        """Return chronological timestamps of all source samples."""
        return [float(s["recorded_at"]) for s in self._samples]

    @property
    def lap_timestamps(self) -> list[tuple[int, float]]:
        """Return (lap_number, recorded_at) for all source completed laps."""
        return [(int(l["lap_number"]), float(l["recorded_at"])) for l in self._laps]

    @property
    def event_timestamps(self) -> list[tuple[str, float]]:
        """Return (event_type, created_at) for all source events."""
        return [(str(e["type"]), float(e["created_at"])) for e in self._events]

    def clock(self) -> float:
        """Return the current simulation timestamp."""
        return self._now

    def set_clock(self, ts: float) -> float:
        """Set the simulation clock without seeding rows (e.g. pre-session check)."""
        self._now = float(ts)
        return self._now

    def start_session(self) -> float:
        """Insert the initial open session row, initial session domain, and running heartbeat."""
        if self._session_started:
            return self._now

        started_at = float(self._session_row["started_at"])
        self._now = max(self._now, started_at)
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, ended_at, capabilities)
                VALUES (?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    self._session_row["session_uid"],
                    self._session_row["game_id"],
                    self._session_row["track"],
                    self._session_row["session_type"],
                    started_at,
                    self._session_row["capabilities"],
                ),
            )
            self._target_session_id = int(cur.lastrowid)
            if "session" in self._final_domains:
                sess_payload, orig_ts, _ = self._final_domains["session"]
                init_sess = dict(sess_payload)
                if init_sess.get("session_time_left_s") is not None:
                    init_sess["session_time_left_s"] = round(
                        float(init_sess["session_time_left_s"]) + max(0.0, orig_ts - started_at),
                        1,
                    )
                self._seq += 1
                self._conn.execute(
                    """
                    INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
                    VALUES (?, 'session', ?, ?, ?)
                    """,
                    (self._target_session_id, json.dumps(init_sess), started_at, self._seq),
                )
            self._conn.execute(
                """
                INSERT INTO heartbeat (id, updated_at, game_id, status)
                VALUES (1, ?, ?, 'running')
                ON CONFLICT (id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    game_id    = excluded.game_id,
                    status     = excluded.status
                """,
                (self._now, self._session_row["game_id"]),
            )
        self._session_started = True
        return self._now

    def advance_to(self, target_ts: float) -> dict[str, int]:
        """Advance simulation clock to target_ts and seed all samples/laps/events up to it."""
        if not self._session_started:
            self.start_session()
        assert self._target_session_id is not None

        target_ts = max(self._now, float(target_ts))
        self._now = target_ts

        new_samples: list[dict[str, Any]] = []
        while (
            self._sample_idx < len(self._samples)
            and float(self._samples[self._sample_idx]["recorded_at"]) <= target_ts
        ):
            new_samples.append(self._samples[self._sample_idx])
            self._sample_idx += 1

        new_laps: list[dict[str, Any]] = []
        while (
            self._lap_idx < len(self._laps)
            and float(self._laps[self._lap_idx]["recorded_at"]) <= target_ts
        ):
            new_laps.append(self._laps[self._lap_idx])
            self._lap_idx += 1

        new_events: list[dict[str, Any]] = []
        while (
            self._event_idx < len(self._events)
            and float(self._events[self._event_idx]["created_at"]) <= target_ts
        ):
            new_events.append(self._events[self._event_idx])
            self._event_idx += 1

        source_ended_at = (
            float(self._session_row["ended_at"])
            if self._session_row["ended_at"] is not None
            else None
        )
        reached_end = source_ended_at is not None and target_ts >= source_ended_at

        with self._conn:
            for s in new_samples:
                self._conn.execute(
                    """
                    INSERT INTO samples (session_id, lap_number, sector, recorded_at, game_time_s, payload)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self._target_session_id,
                        s["lap_number"],
                        s["sector"],
                        s["recorded_at"],
                        s["game_time_s"],
                        s["payload"],
                    ),
                )

            for lap in new_laps:
                self._conn.execute(
                    """
                    INSERT INTO laps (
                        session_id, lap_number, driver_car_index, lap_time_ms,
                        sector1_ms, sector2_ms, sector3_ms, compound,
                        fuel_start_kg, fuel_end_kg, is_valid, recorded_at, completed_game_time_s
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (session_id, driver_car_index, lap_number) DO UPDATE SET
                        lap_time_ms = excluded.lap_time_ms,
                        sector1_ms = excluded.sector1_ms,
                        sector2_ms = excluded.sector2_ms,
                        sector3_ms = excluded.sector3_ms,
                        compound = excluded.compound,
                        fuel_start_kg = excluded.fuel_start_kg,
                        fuel_end_kg = excluded.fuel_end_kg,
                        is_valid = excluded.is_valid,
                        recorded_at = excluded.recorded_at,
                        completed_game_time_s = excluded.completed_game_time_s
                    """,
                    (
                        self._target_session_id,
                        lap["lap_number"],
                        lap["driver_car_index"],
                        lap["lap_time_ms"],
                        lap["sector1_ms"],
                        lap["sector2_ms"],
                        lap["sector3_ms"],
                        lap["compound"],
                        lap["fuel_start_kg"],
                        lap["fuel_end_kg"],
                        lap["is_valid"],
                        lap["recorded_at"],
                        lap["completed_game_time_s"],
                    ),
                )

            for ev in new_events:
                self._conn.execute(
                    """
                    INSERT INTO events (
                        session_id, type, priority, lap, created_at,
                        valid_until, dedupe_key, game_time_s, payload
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self._target_session_id,
                        ev["type"],
                        ev["priority"],
                        ev["lap"],
                        ev["created_at"],
                        ev["valid_until"],
                        ev["dedupe_key"],
                        ev["game_time_s"],
                        ev["payload"],
                    ),
                )

            if reached_end:
                self._seq += 1
                for domain, (payload, _, _) in self._final_domains.items():
                    self._conn.execute(
                        """
                        INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT (session_id, domain) DO UPDATE SET
                            payload = excluded.payload,
                            updated_at = excluded.updated_at,
                            seq = excluded.seq
                        """,
                        (self._target_session_id, domain, json.dumps(payload), target_ts, self._seq),
                    )
                self._conn.execute(
                    "UPDATE sessions SET ended_at = ? WHERE id = ?",
                    (source_ended_at, self._target_session_id),
                )
                self._session_ended = True
            elif self._sample_idx > 0:
                latest_sample = self._samples[self._sample_idx - 1]
                sample_ts = float(latest_sample["recorded_at"])
                sample_lap = (
                    int(latest_sample["lap_number"])
                    if latest_sample["lap_number"] is not None
                    else 1
                )
                sample_payload = json.loads(latest_sample["payload"])
                self._seq += 1

                for domain in ("own_car", "fuel", "tyres", "weather", "flags"):
                    if domain in sample_payload:
                        self._conn.execute(
                            """
                            INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT (session_id, domain) DO UPDATE SET
                                payload = excluded.payload,
                                updated_at = excluded.updated_at,
                                seq = excluded.seq
                            """,
                            (
                                self._target_session_id,
                                domain,
                                json.dumps(sample_payload[domain]),
                                sample_ts,
                                self._seq,
                            ),
                        )

                if "session" in self._final_domains:
                    sess_payload, orig_ts, _ = self._final_domains["session"]
                    adj_sess = dict(sess_payload)
                    if adj_sess.get("session_time_left_s") is not None:
                        adj_sess["session_time_left_s"] = round(
                            float(adj_sess["session_time_left_s"]) + max(0.0, orig_ts - sample_ts),
                            1,
                        )
                    self._conn.execute(
                        """
                        INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
                        VALUES (?, 'session', ?, ?, ?)
                        ON CONFLICT (session_id, domain) DO UPDATE SET
                            payload = excluded.payload,
                            updated_at = excluded.updated_at,
                            seq = excluded.seq
                        """,
                        (self._target_session_id, json.dumps(adj_sess), sample_ts, self._seq),
                    )

                if "standings" in self._final_domains and "own_car" in sample_payload:
                    st_payload, _, _ = self._final_domains["standings"]
                    adj_st = _update_standings_snapshot(
                        st_payload,
                        sample_payload["own_car"],
                        sample_lap,
                    )
                    self._conn.execute(
                        """
                        INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
                        VALUES (?, 'standings', ?, ?, ?)
                        ON CONFLICT (session_id, domain) DO UPDATE SET
                            payload = excluded.payload,
                            updated_at = excluded.updated_at,
                            seq = excluded.seq
                        """,
                        (self._target_session_id, json.dumps(adj_st), sample_ts, self._seq),
                    )

            self._conn.execute(
                """
                INSERT INTO heartbeat (id, updated_at, game_id, status)
                VALUES (1, ?, ?, 'running')
                ON CONFLICT (id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    game_id    = excluded.game_id,
                    status     = excluded.status
                """,
                (target_ts, self._session_row["game_id"]),
            )

        return {
            "samples": len(new_samples),
            "laps": len(new_laps),
            "events": len(new_events),
        }

    def advance_clock_only(self, delta_s: float) -> float:
        """Advance only the simulation clock without updating DB rows (simulates telemetry stall)."""
        self._now += float(delta_s)
        return self._now

    def finish_session(self, stopped_at: float | None = None) -> float:
        """Advance to session end (if needed) and mark the sampler heartbeat stopped."""
        if not self._session_started:
            self.start_session()
        if self._session_row["ended_at"] is not None and not self._session_ended:
            self.advance_to(float(self._session_row["ended_at"]))
        stop_ts = float(stopped_at) if stopped_at is not None else self._now
        self._now = max(self._now, stop_ts)
        with self._conn:
            if self._target_session_id is not None:
                self._conn.execute(
                    "UPDATE sessions SET ended_at = COALESCE(ended_at, ?) WHERE id = ?",
                    (self._now, self._target_session_id),
                )
            self._conn.execute(
                """
                INSERT INTO heartbeat (id, updated_at, game_id, status)
                VALUES (1, ?, ?, 'stopped')
                ON CONFLICT (id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    game_id    = excluded.game_id,
                    status     = excluded.status
                """,
                (self._now, self._session_row["game_id"]),
            )
        return self._now

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> IncrementalDbSimulator:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def run_timeline_demo(
    source_db: Path | str,
    target_db: Path | str = ":memory:",
) -> dict[str, Any]:
    """Run an incremental multi-stage race simulation and return tool/event observations."""
    with IncrementalDbSimulator(source_db, target_db) as sim:
        with LocalHarness.from_db(sim.conn, clock=sim.clock, initial_cursor=0) as harness:
            stages: list[dict[str, Any]] = []

            def record_stage(
                label: str,
                tool_calls: list[tuple[str, dict[str, Any]]],
            ) -> None:
                polled = [ev.type for ev in harness.poll_events()]
                results: dict[str, Any] = {}
                for name, args in tool_calls:
                    res = harness.call(name, args)
                    results[name] = {
                        "available": res.available,
                        "data_age": res.data_age,
                        "reason": res.reason,
                        "data": res.data,
                    }
                stages.append(
                    {
                        "stage": label,
                        "clock_s": round(sim.clock(), 3),
                        "polled_events": polled,
                        "tools": results,
                    }
                )

            sim.set_clock(max(1.0, float(sim.session_meta["started_at"]) - 5.0))
            record_stage("pre_session", [("get_race_summary", {})])

            sim.start_session()
            sample_ts = sim.sample_timestamps
            lap_ts = sim.lap_timestamps
            first_sample_t = sample_ts[0] if sample_ts else sim.clock()
            sim.advance_to(first_sample_t + 1.0)
            record_stage(
                "lap1_start",
                [("get_capabilities", {}), ("get_tyre_status", {}), ("get_fuel_status", {})],
            )

            if len(lap_ts) >= 2:
                sim.advance_to(lap_ts[1][1] + 2.0)
                record_stage(
                    "mid_race_early",
                    [("get_leaderboard", {"top_n": 5, "around_player": 1}), ("get_gap_to", {"target": "ahead"})],
                )

            if len(lap_ts) >= 3:
                sim.advance_to(lap_ts[2][1] + 5.0)
                record_stage(
                    "mid_race_late",
                    [
                        ("get_fuel_status", {}),
                        ("get_tyre_status", {}),
                        ("subscribe", {"event_type": "car_damage"}),
                        ("mute_for", {"event_type": "yellow_flag", "laps": 1}),
                    ],
                )

            sim.advance_clock_only(7.0)
            record_stage("telemetry_stall", [("get_race_summary", {})])

            end_ts = (
                float(sim.session_meta["ended_at"])
                if sim.session_meta["ended_at"] is not None
                else (sample_ts[-1] if sample_ts else sim.clock())
            )
            sim.advance_to(max(sim.clock(), end_ts))
            record_stage(
                "race_finish",
                [("get_recent_events", {"n": 20}), ("get_fuel_status", {}), ("get_race_summary", {})],
            )
            sim.finish_session()

            return {
                "source_db": str(source_db),
                "target_db": str(target_db),
                "stages": stages,
            }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Incrementally simulate a race DB and exercise harness tools across stages."
    )
    parser.add_argument("source_db", type=Path, help="Source captured SQLite DB (read-only)")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional output SQLite DB path (defaults to :memory:)",
    )
    parser.add_argument("--json", action="store_true", help="Print full JSON timeline report")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    target: Path | str = args.out if args.out is not None else ":memory:"
    try:
        report = run_timeline_demo(args.source_db, target)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"Simulated {report['source_db']} -> {report['target_db']} ({len(report['stages'])} stages):")
    for st in report["stages"]:
        tool_summary = ", ".join(
            f"{name}={'ok' if info['available'] else 'unavail'}"
            for name, info in st["tools"].items()
        )
        print(
            f"  [{st['stage']} t={st['clock_s']:.3f}s] "
            f"polled={st['polled_events']} | {tool_summary}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
