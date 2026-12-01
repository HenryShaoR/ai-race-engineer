"""LapSink: records completed laps on lap transitions."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame
from racing.common.db import UPSERT_LAP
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
            UPSERT_LAP,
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
