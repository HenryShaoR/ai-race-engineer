"""CLI and helper to inspect the contents of the sampler SQLite database."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from racing.common.db import connect_db


def inspect_database(db_path: Path | str, session_id: int | None = None) -> dict[str, Any]:
    """Return a structured summary of sessions, heartbeat, current_state, laps, samples, and events."""
    conn = connect_db(db_path, read_only=True)
    try:
        sess_where, sess_params = (
            ("WHERE id = ?", (session_id,)) if session_id is not None else ("", ())
        )
        child_where, child_params = (
            ("WHERE session_id = ?", (session_id,)) if session_id is not None else ("", ())
        )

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
            for row in conn.execute(
                f"SELECT * FROM sessions {sess_where} ORDER BY id",
                sess_params,
            ).fetchall()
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
                f"SELECT session_id, domain, updated_at, seq FROM current_state {child_where} ORDER BY session_id, domain",
                child_params,
            ).fetchall()
        ]

        laps = [
            dict(row)
            for row in conn.execute(
                "SELECT session_id, lap_number, lap_time_ms, sector1_ms, sector2_ms, sector3_ms, compound, is_valid, completed_game_time_s "
                f"FROM laps {child_where} ORDER BY session_id, lap_number",
                child_params,
            ).fetchall()
        ]

        sample_count = int(
            conn.execute(f"SELECT COUNT(*) AS cnt FROM samples {child_where}", child_params).fetchone()["cnt"]
        )

        events = [
            {
                "id": row["id"],
                "session_id": row["session_id"],
                "type": row["type"],
                "priority": row["priority"],
                "lap": row["lap"],
                "created_at": row["created_at"],
                "valid_until": row["valid_until"],
                "game_time_s": row["game_time_s"],
                "payload": json.loads(row["payload"]),
            }
            for row in conn.execute(
                f"SELECT * FROM events {child_where} ORDER BY id",
                child_params,
            ).fetchall()
        ]

        has_conv_table = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'conversation_turns'"
            ).fetchone()
            is not None
        )
        conversation_turns = (
            [
                {
                    "id": row["id"],
                    "session_id": row["session_id"],
                    "created_at": row["created_at"],
                    "lap": row["lap"],
                    "turn_kind": row["turn_kind"],
                    "provider": row["provider"],
                    "model": row["model"],
                    "text_in": row["text_in"],
                    "text_out": row["text_out"],
                    "tool_calls": json.loads(row["tool_calls"]) if row["tool_calls"] else [],
                    "cancelled": bool(row["cancelled"]),
                    "latency_ms": json.loads(row["latency_ms"]) if row["latency_ms"] else {},
                }
                for row in conn.execute(
                    f"SELECT * FROM conversation_turns {child_where} ORDER BY id",
                    child_params,
                ).fetchall()
            ]
            if has_conv_table
            else []
        )

        return {
            "sessions": sessions,
            "heartbeat": heartbeat,
            "current_domains": current_domains,
            "laps": laps,
            "sample_count": sample_count,
            "events": events,
            "conversation_turns": conversation_turns,
        }
    finally:
        conn.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inspect a race-engineer SQLite database.")
    parser.add_argument("db_path", type=Path, help="Path to SQLite database file")
    parser.add_argument("--json", action="store_true", help="Output raw JSON summary")
    parser.add_argument("--session-id", type=int, default=None, help="Filter summary to a single session ID")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    summary = inspect_database(args.db_path, session_id=args.session_id)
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
    print(f"Laps ({len(summary['laps'])}):")
    for lap in summary["laps"]:
        print(
            f"  [session={lap['session_id']}] lap={lap['lap_number']} "
            f"time_ms={lap['lap_time_ms']} s1={lap['sector1_ms']} "
            f"s2={lap['sector2_ms']} s3={lap['sector3_ms']} "
            f"compound={lap['compound']} valid={lap['is_valid']}"
        )
    print(f"Samples: {summary['sample_count']}")
    print(f"Events ({len(summary['events'])}):")
    for ev in summary["events"]:
        print(
            f"  #{ev['id']} [session={ev['session_id']}] {ev['type']} "
            f"(lap={ev['lap']}, valid_until={ev['valid_until']}): {ev['payload']}"
        )
    conv_turns = summary.get("conversation_turns", [])
    print(f"Conversation turns ({len(conv_turns)}):")
    for turn in conv_turns:
        print(
            f"  #{turn['id']} [session={turn['session_id']} lap={turn['lap']} "
            f"kind={turn['turn_kind']} cancelled={turn['cancelled']}] "
            f"in={turn['text_in']!r} | out={turn['text_out']!r}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
