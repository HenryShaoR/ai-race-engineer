"""LapSink: records completed laps on lap transitions."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame
from racing.sampler.context import FrameContext
from racing.sampler.sinks.base import Sink, WriteBatch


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


class LapSink(Sink):
    """Inserts one row into laps whenever FrameContext reports a lap completion."""

    def on_frame(
        self,
        frame: CanonicalFrame,
        ctx: FrameContext,
        batch: WriteBatch,
    ) -> None:
        if ctx.session_id is None:
            return
        if ctx.rewound and ctx.rewind_to_game_time_s is not None:
            batch.add(
                "DELETE FROM laps WHERE session_id = ? AND completed_game_time_s > ?",
                (ctx.session_id, ctx.rewind_to_game_time_s),
            )
        if not ctx.lap_changed or ctx.completed_lap_number is None:
            return

        raw = extract_completed_lap(frame, ctx)
        batch.add(
            """
            INSERT INTO laps (
                session_id, lap_number, driver_car_index, lap_time_ms,
                sector1_ms, sector2_ms, sector3_ms, compound,
                fuel_start_kg, fuel_end_kg, is_valid, recorded_at, completed_game_time_s,
                position_start, position_end
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (session_id, driver_car_index, lap_number) DO UPDATE SET
                lap_time_ms           = excluded.lap_time_ms,
                sector1_ms            = excluded.sector1_ms,
                sector2_ms            = excluded.sector2_ms,
                sector3_ms            = excluded.sector3_ms,
                compound              = excluded.compound,
                fuel_start_kg         = excluded.fuel_start_kg,
                fuel_end_kg           = excluded.fuel_end_kg,
                is_valid              = excluded.is_valid,
                recorded_at           = excluded.recorded_at,
                completed_game_time_s = excluded.completed_game_time_s,
                position_start        = excluded.position_start,
                position_end          = excluded.position_end
            """,
            (
                ctx.session_id,
                raw["lap_number"],
                raw["car_idx"],
                raw["lap_time_ms"],
                raw["sector1_ms"],
                raw["sector2_ms"],
                raw["sector3_ms"],
                raw["compound"],
                raw["fuel_start_kg"],
                raw["fuel_end_kg"],
                1 if raw["is_valid"] else 0,
                frame.timestamp_s,
                frame.game_time_s,
                raw["position_start"],
                raw["position_end"],
            ),
        )
