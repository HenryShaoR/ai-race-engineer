"""A track's outline for the GUI's map, built from the player's own driving.

The trace holds where the player's car was ten times a second. The outline is one clean lap of
it (valid, fully covered, never in the pits), the fastest such lap at the track, resampled to a
point every few metres of lap distance. Every other car is then placed on it by its own lap
distance, so other cars' positions are never needed. Built when asked for: a lap is ~1,000 rows.
"""

from __future__ import annotations

import bisect
import itertools
import sqlite3
from typing import Any

IN_PITS = 2  # traces.status bit (migration 005)
STEP_M = 5.0
MAX_GAP_M = 80.0  # a hole in the trace wider than this (a missed second at speed) spoils the lap
CANDIDATE_LAPS = 10


def resample(points: list[tuple[float, float, float]], length_m: float, step_m: float = STEP_M) -> list[list[float]]:
    """(lap distance, x, z) points as [x, z] every ``step_m`` metres from 0 to the line."""
    pts = sorted(p for p in points if 0.0 <= p[0] <= length_m)
    dists = [p[0] for p in pts]
    out: list[list[float]] = []
    for i in range(int(length_m // step_m) + 1):
        d = i * step_m
        j = min(max(bisect.bisect_left(dists, d), 1), len(pts) - 1)
        (d0, x0, z0), (d1, x1, z1) = pts[j - 1], pts[j]
        f = 0.0 if d1 == d0 else min(1.0, max(0.0, (d - d0) / (d1 - d0)))
        out.append([round(x0 + (x1 - x0) * f, 1), round(z0 + (z1 - z0) * f, 1)])
    return out


def covers_lap(points: list[tuple[float, float, float]], length_m: float) -> bool:
    """Whether the points run from the line to the line with no large hole."""
    dists = sorted(p[0] for p in points if 0.0 <= p[0] <= length_m)
    if len(dists) < 10:
        return False
    gaps = [b - a for a, b in itertools.pairwise(dists)]
    return dists[0] <= MAX_GAP_M and length_m - dists[-1] <= MAX_GAP_M and max(gaps) <= MAX_GAP_M


def _track_length(conn: sqlite3.Connection, session_id: int) -> float | None:
    row = conn.execute(
        "SELECT json_extract(payload, '$.track_length_m') FROM current_state WHERE session_id = ? AND domain = 'session'",
        (session_id,),
    ).fetchone()
    return float(row[0]) if row is not None and row[0] else None


def _candidate_laps(conn: sqlite3.Connection, game_id: str, track: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT l.session_id, l.lap_number, l.lap_time_ms FROM laps l JOIN sessions s ON s.id = l.session_id
        WHERE s.game_id = ? AND s.track = ? AND l.is_valid = 1 AND l.lap_time_ms > 0
          AND EXISTS (SELECT 1 FROM traces t WHERE t.session_id = l.session_id AND t.lap_number = l.lap_number
                      AND t.world_x IS NOT NULL)
        ORDER BY l.lap_time_ms ASC LIMIT ?
        """,
        (game_id, track, CANDIDATE_LAPS),
    ).fetchall()


def track_outline(conn: sqlite3.Connection, game_id: str, track: str, step_m: float = STEP_M) -> dict[str, Any] | None:
    """The outline of ``track`` in ``game_id`` from the fastest clean lap driven there, or None."""
    for lap in _candidate_laps(conn, game_id, track):
        length = _track_length(conn, lap["session_id"])
        rows = conn.execute(
            "SELECT lap_distance_m, world_x, world_z, status FROM traces "
            "WHERE session_id = ? AND lap_number = ? AND world_x IS NOT NULL AND lap_distance_m IS NOT NULL",
            (lap["session_id"], lap["lap_number"]),
        ).fetchall()
        if not length or any(int(r["status"]) & IN_PITS for r in rows):
            continue
        points = [(float(r["lap_distance_m"]), float(r["world_x"]), float(r["world_z"])) for r in rows]
        if not covers_lap(points, length):
            continue
        return {
            "game_id": game_id, "track": track, "session_id": lap["session_id"], "lap_number": lap["lap_number"],
            "lap_time_ms": lap["lap_time_ms"], "length_m": length, "step_m": step_m,
            "points": resample(points, length, step_m),
        }
    return None
