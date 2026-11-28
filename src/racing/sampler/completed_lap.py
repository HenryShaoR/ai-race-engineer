"""The completed lap's row: shared by LapSink (laps table) and LapRule (lap_completed event)."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame
from racing.sampler.context import FrameContext


def extract_completed_lap(frame: CanonicalFrame, ctx: FrameContext) -> dict[str, Any]:
    """Extract normalized metrics for the lap that just completed on this tick."""
    prev = ctx.prev_frame
    car_idx = (
        frame.standings.player_car_index
        if frame.standings is not None and frame.standings.player_car_index is not None
        else 0
    )
    lap_time_ms = frame.own_car.last_lap_time_ms if frame.own_car is not None else None
    s1 = ctx.last_sector1_ms
    s2 = ctx.last_sector2_ms
    s3 = (
        lap_time_ms - s1 - s2
        if (lap_time_ms is not None and s1 is not None and s2 is not None and lap_time_ms > s1 + s2)
        else None
    )

    compound = None
    if prev is not None and prev.tyres is not None:
        compound = prev.tyres.visual_compound or prev.tyres.compound
    elif frame.tyres is not None:
        compound = frame.tyres.visual_compound or frame.tyres.compound

    fuel_end = None
    if frame.fuel is not None and frame.fuel.fuel_in_tank_kg is not None:
        fuel_end = frame.fuel.fuel_in_tank_kg
    elif prev is not None and prev.fuel is not None:
        fuel_end = prev.fuel.fuel_in_tank_kg

    position_end = None
    if frame.own_car is not None and frame.own_car.position is not None:
        position_end = frame.own_car.position
    elif prev is not None and prev.own_car is not None:
        position_end = prev.own_car.position

    is_valid = True
    if frame.own_car is not None and frame.own_car.last_lap_invalid is not None:
        is_valid = not frame.own_car.last_lap_invalid
    elif prev is not None and prev.own_car is not None and prev.own_car.current_lap_invalid:
        is_valid = False

    return {
        "car_idx": car_idx,
        "lap_number": ctx.completed_lap_number,
        "lap_time_ms": lap_time_ms,
        "sector1_ms": s1,
        "sector2_ms": s2,
        "sector3_ms": s3,
        "compound": compound,
        "fuel_start_kg": ctx.lap_fuel_start_kg,
        "fuel_end_kg": fuel_end,
        "position_start": ctx.lap_position_start,
        "position_end": position_end,
        "is_valid": is_valid,
    }
