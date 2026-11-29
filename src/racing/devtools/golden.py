"""Golden replay snapshots: guard refactors against behaviour changes.

``dump_replay`` replays a recording into a fresh DB and returns a deterministic dump of what
the sampler wrote (sessions, laps, events, current_state, samples) and of every read-only
harness tool. Two dumps are equal exactly when the refactored code behaves the same.

    racing-golden record data/*.rec     # write <rec>.golden.json next to each recording
    racing-golden check data/*.rec      # replay again and diff against the stored dump

Recordings and their dumps stay local (``data/`` is not committed).
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import math
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.replay import RecordingReader, ReplayBuffer
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler

# Tables the sampler writes, with the columns that carry no behaviour (row ids).
_TABLES: dict[str, tuple[str, ...]] = {
    "sessions": ("id",),
    "laps": ("id",),
    "events": ("id",),
    "current_state": (),
    "samples": ("id",),
    "traces": ("id",),
    "pit_stops": ("id",),
}
_JSON_COLUMNS = {"capabilities", "payload"}
# Tools that only read; called with these arguments.
_TOOL_CALLS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("get_capabilities", {}),
    ("get_event_types", {}),
    ("get_recent_events", {}),
    ("get_lap_times", {}),
    ("get_fuel_status", {}),
    ("get_tyre_status", {}),
    ("get_ers_status", {}),
    ("get_leaderboard", {}),
    ("get_gap_to", {"target": "ahead"}),
    ("get_gap_to", {"target": "behind"}),
    ("get_gap_to", {"target": "leader"}),
    ("get_pit_rejoin_estimate", {}),
    ("get_pit_rejoin_estimate", {"stationary_s": 30.0}),
    ("get_track_map", {}),
    ("get_race_summary", {}),
)
_FLOAT_DIGITS = 6


def _normalise(value: Any) -> Any:
    """Round floats so arithmetic reordering in a refactor does not show as a change."""
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        return round(value, _FLOAT_DIGITS)
    if isinstance(value, dict):
        return {str(k): _normalise(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalise(v) for v in value]
    return value


def _digest(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Count, hash and ends of a long table, so snapshots stay small but any change shows."""
    text = json.dumps(_normalise(rows), sort_keys=True)
    return {
        "count": len(rows),
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "first": rows[0] if rows else None,
        "last": rows[-1] if rows else None,
    }


def _dump_tables(conn: sqlite3.Connection, *, full_samples: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for table, skip in _TABLES.items():
        cur = conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
        cols = [c[0] for c in cur.description]
        rows = []
        for row in cur.fetchall():
            rec = {}
            for col, val in zip(cols, row):
                if col in skip:
                    continue
                rec[col] = json.loads(val) if col in _JSON_COLUMNS and isinstance(val, str) else val
            rows.append(rec)
        out[table] = _digest(rows) if table in ("samples", "traces") and not full_samples else rows
    return out


def _dump_tools(conn: sqlite3.Connection, now: float) -> dict[str, Any]:
    from racing.app.harness import LocalHarness

    out: dict[str, Any] = {}
    with LocalHarness.from_db(conn, clock=lambda: now, stale_threshold_s=1e9) as h:
        out["list_tools"] = sorted(t["name"] for t in h.list_tools())
        for name, args in _TOOL_CALLS:
            key = name + (f"({json.dumps(args, sort_keys=True)})" if args else "")
            out[key] = h.call(name, args).to_dict()
    return out


def dump_replay(
    rec: Path, *, game_id: str | None = None, composite: bool | None = None, full_samples: bool = False
) -> dict[str, Any]:
    """Replay ``rec`` into a temporary DB and return the normalised dump.

    ``samples`` is reduced to a digest unless ``full_samples`` (for debugging a change).
    """
    header = RecordingReader(rec).read_header()
    game_id = game_id or header.game_id
    if composite is None:
        composite = header.transport == "composite"
    decoder = default_registry().get(game_id).decoder(composite=composite)
    with tempfile.TemporaryDirectory() as tmp:
        conn = connect_db(Path(tmp) / "golden.db")
        try:
            apply_migrations(conn)
            buf = ReplayBuffer(rec, speed=0.0)
            sampler = Sampler(buffer=buf, decoder=decoder, conn=conn, clock=lambda: buf.last_timestamp_s)
            sampler.run_replay()
            end = buf.last_timestamp_s
            dump = {"game_id": game_id, "composite": composite, **_dump_tables(conn, full_samples=full_samples), "tools": _dump_tools(conn, end)}
        finally:
            conn.close()
    return _normalise(dump)


def to_text(dump: dict[str, Any]) -> str:
    return json.dumps(dump, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def diff(expected: str, actual: str, *, name: str, context: int = 3, limit: int = 200) -> str:
    lines = list(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), f"{name} (golden)", f"{name} (now)", n=context, lineterm=""
    ))
    if len(lines) > limit:
        lines = lines[:limit] + [f"... {len(lines) - limit} more diff lines"]
    return "\n".join(lines)


def _golden_path(rec: Path) -> Path:
    return rec.with_name(rec.name + ".golden.json")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="racing-golden", description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("record", "check"))
    parser.add_argument("recordings", nargs="+", type=Path)
    parser.add_argument("--full-samples", action="store_true", help="keep every samples row (large)")
    args = parser.parse_args(argv)
    failed = 0
    for rec in args.recordings:
        golden = _golden_path(rec)
        text = to_text(dump_replay(rec, full_samples=args.full_samples))
        if args.mode == "record":
            golden.write_text(text, encoding="utf-8")
            print(f"recorded {golden}")
            continue
        if not golden.exists():
            print(f"MISSING  {golden} (run record first)")
            failed += 1
            continue
        expected = golden.read_text(encoding="utf-8")
        if expected == text:
            print(f"OK       {rec}")
        else:
            failed += 1
            print(f"CHANGED  {rec}\n{diff(expected, text, name=rec.name)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
