"""LapSink: records completed laps on lap transitions."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame
from racing.sampler.completed_lap import extract_completed_lap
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
