"""CLI and helper to inspect the contents of the sampler SQLite database."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from racing.common.db import connect_db


def inspect_database(db_path: Path | str) -> dict[str, Any]:
    """Return a structured summary of sessions, heartbeat, current_state, laps, samples, and events."""
    conn = connect_db(db_path, read_only=True)
    try:
        sessions = [
            {
                "id": row["id"],
                "session_uid": row["session_uid"],
                "game_id": row["game_id"],
                "track": row["track"],
                "session_type": row["session_type"],
                "started_at": row["started_at"],
                "ended_at": row["ended_at"],
                "native_capabilities": sum(
                    1
                    for v in json.loads(row["capabilities"]).values()
                    if v == "native"
                ),
            }
            for row in conn.execute("SELECT * FROM sessions ORDER BY id").fetchall()
        ]

        hb_row = conn.execute("SELECT * FROM heartbeat WHERE id = 1").fetchone()
        heartbeat = dict(hb_row) if hb_row is not None else None

        current_domains = [
            {
                "session_id": row["session_id"],
                "domain": row["domain"],
                "updated_at": row["updated_at"],
                "seq": row["seq"],
            }
            for row in conn.execute(
                "SELECT session_id, domain, updated_at, seq FROM current_state ORDER BY session_id, domain"
            ).fetchall()
        ]

        laps = [
            dict(row)
            for row in conn.execute(
                "SELECT session_id, lap_number, lap_time_ms, sector1_ms, sector2_ms, sector3_ms, compound, is_valid "
                "FROM laps ORDER BY session_id, lap_number"
            ).fetchall()
        ]

        sample_count = int(conn.execute("SELECT COUNT(*) AS cnt FROM samples").fetchone()["cnt"])

        events = [
            {
                "id": row["id"],
                "session_id": row["session_id"],
                "type": row["type"],
                "priority": row["priority"],
                "lap": row["lap"],
                "created_at": row["created_at"],
                "valid_until": row["valid_until"],
                "payload": json.loads(row["payload"]),
            }
            for row in conn.execute("SELECT * FROM events ORDER BY id").fetchall()
        ]

        return {
            "sessions": sessions,
            "heartbeat": heartbeat,
            "current_domains": current_domains,
            "laps": laps,
            "sample_count": sample_count,
            "events": events,
        }
    finally:
        conn.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inspect a race-engineer SQLite database.")
    parser.add_argument("db_path", type=Path, help="Path to SQLite database file")
    parser.add_argument("--json", action="store_true", help="Output raw JSON summary")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    summary = inspect_database(args.db_path)
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0

    print(f"Sessions ({len(summary['sessions'])}):")
    for sess in summary["sessions"]:
        print(
            f"  #{sess['id']} game={sess['game_id']} type={sess['session_type']} "
            f"track={sess['track']} native_caps={sess['native_capabilities']}"
        )
    print(f"Heartbeat: {summary['heartbeat']}")
    print(f"Current domains: {len(summary['current_domains'])}")
    print(f"Laps ({len(summary['laps'])}): {summary['laps']}")
    print(f"Samples: {summary['sample_count']}")
    print(f"Events ({len(summary['events'])}):")
    for ev in summary["events"]:
        print(f"  #{ev['id']} {ev['type']} (lap={ev['lap']}, valid_until={ev['valid_until']}): {ev['payload']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
