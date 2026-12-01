"""Shared lap formatting and canonical lap object builders."""

from __future__ import annotations

from typing import Any

from racing.common.units import ms_to_s


def format_lap_time_ms(ms: int | None) -> str | None:
    """Format milliseconds as 'M:SS.mmm' (>= 60s) or 'S.mmm' (< 60s), or None if absent/invalid."""
    if ms is None or ms <= 0:
        return None
    total_ms = int(ms)
    if total_ms >= 60_000:
        minutes, rem_ms = divmod(total_ms, 60_000)
        return f"{minutes}:{ms_to_s(rem_ms):06.3f}"
    return f"{ms_to_s(total_ms):.3f}"


def _norm_positive_ms(ms: int | None) -> int | None:
    if ms is None or ms <= 0:
        return None
    return int(ms)


def build_lap_entry(
    *,
    lap_number: int,
    lap_time_ms: int | None,
    sector1_ms: int | None,
    sector2_ms: int | None,
    sector3_ms: int | None,
    is_valid: bool,
    compound: str | None,
    position_start: int | None,
    position_end: int | None,
    fuel_start_kg: float | None,
    fuel_end_kg: float | None,
    best_valid_lap_time_ms: int | None,
    prev_lap_time_ms: int | None,
    is_personal_best: bool,
    is_session_fastest: bool | None = None,
    validity_known: bool = True,
) -> dict[str, Any]:
    """Build the canonical lap summary dict shared by get_lap_times and lap_completed."""
    norm_lap_ms = _norm_positive_ms(lap_time_ms)
    norm_best_ms = _norm_positive_ms(best_valid_lap_time_ms)
    norm_prev_ms = _norm_positive_ms(prev_lap_time_ms)

    position_delta = (
        int(position_start) - int(position_end)
        if position_start is not None and position_end is not None
        else None
    )
    fuel_used_kg = (
        round(float(fuel_start_kg) - float(fuel_end_kg), 3)
        if fuel_start_kg is not None and fuel_end_kg is not None and fuel_start_kg >= fuel_end_kg
        else None
    )
    delta_to_best_ms = (
        norm_lap_ms - norm_best_ms
        if norm_lap_ms is not None and norm_best_ms is not None
        else None
    )
    delta_to_prev_ms = (
        norm_lap_ms - norm_prev_ms
        if norm_lap_ms is not None and norm_prev_ms is not None
        else None
    )

    entry: dict[str, Any] = {
        "lap_number": int(lap_number),
        "lap_time_ms": norm_lap_ms,
        "lap_time": format_lap_time_ms(norm_lap_ms),
        # None when the game cannot report lap validity (never claim a lap was valid).
        "is_valid": bool(is_valid) if validity_known else None,
        "compound": compound,
        "position_start": int(position_start) if position_start is not None else None,
        "position_end": int(position_end) if position_end is not None else None,
        "position_delta": position_delta,
        "fuel_used_kg": fuel_used_kg,
        "is_personal_best": bool(is_personal_best),
        "delta_to_best_ms": delta_to_best_ms,
        "delta_to_prev_ms": delta_to_prev_ms,
    }
    if is_session_fastest is not None:
        entry["is_session_fastest"] = bool(is_session_fastest)

    s1 = _norm_positive_ms(sector1_ms)
    s2 = _norm_positive_ms(sector2_ms)
    s3 = _norm_positive_ms(sector3_ms)
    if s1 is not None or s2 is not None or s3 is not None:
        entry["sectors"] = {
            "sector1_ms": s1,
            "sector1": format_lap_time_ms(s1),
            "sector2_ms": s2,
            "sector2": format_lap_time_ms(s2),
            "sector3_ms": s3,
            "sector3": format_lap_time_ms(s3),
        }

    return entry


def lap_completed_highlights(payload: dict[str, Any] | Any) -> list[str]:
    """Return notable highlights for a completed lap payload (empty list if routine)."""
    if not isinstance(payload, dict):
        return []
    highlights: list[str] = []
    if payload.get("is_valid") is False:
        highlights.append("lap invalidated")
    if payload.get("delta_to_prev_ms") is not None:
        if payload.get("is_session_fastest") is True:
            highlights.append("new fastest lap of the session")
        elif payload.get("is_personal_best") is True:
            highlights.append("new personal best")
    return highlights
