"""LapSink: records completed laps on lap transitions."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame
from racing.sampler.context import FrameContext
from racing.sampler.sinks.base import Sink, WriteBatch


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

        is_valid = 1
        if prev is not None and prev.own_car is not None and prev.own_car.current_lap_invalid:
            is_valid = 0

        batch.add(
            """
            INSERT INTO laps (
                session_id, lap_number, driver_car_index, lap_time_ms,
                sector1_ms, sector2_ms, sector3_ms, compound,
                fuel_start_kg, fuel_end_kg, is_valid, recorded_at, completed_game_time_s
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                completed_game_time_s = excluded.completed_game_time_s
            """,
            (
                ctx.session_id,
                ctx.completed_lap_number,
                car_idx,
                lap_time_ms,
                s1,
                s2,
                s3,
                compound,
                ctx.lap_fuel_start_kg,
                fuel_end,
                is_valid,
                frame.timestamp_s,
                frame.game_time_s,
            ),
        )
