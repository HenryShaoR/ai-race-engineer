"""SampleSink: writes downsampled telemetry snapshots to the samples table."""

from __future__ import annotations

import json

from racing.common.canonical import CanonicalFrame, Provenance
from racing.sampler.context import FrameContext
from racing.sampler.sinks.base import Sink, WriteBatch


class SampleSink(Sink):
    """Persists downsampled historical snapshots at fixed cadence or sector changes."""

    def __init__(self, min_interval_s: float = 0.5) -> None:
        self.min_interval_s = float(min_interval_s)
        self._last_sample_ts: float | None = None
        self._last_sector: int | None = None

    def on_frame(
        self,
        frame: CanonicalFrame,
        ctx: FrameContext,
        batch: WriteBatch,
    ) -> None:
        if ctx.session_id is None:
            return
        if ctx.session_changed:
            self._last_sample_ts = None
            self._last_sector = None
        if ctx.rewound:
            self._last_sample_ts = None
            self._last_sector = None
            if ctx.rewind_to_game_time_s is not None:
                batch.add(
                    "DELETE FROM samples WHERE session_id = ? AND game_time_s > ?",
                    (ctx.session_id, ctx.rewind_to_game_time_s),
                )

        if frame.own_car is None and frame.field_provenance("own_car.current_lap") != Provenance.UNAVAILABLE:
            return

        sector = frame.own_car.sector if frame.own_car is not None else None
        lap_num = frame.own_car.current_lap if frame.own_car is not None else None
        sector_changed = sector is not None and self._last_sector is not None and sector != self._last_sector
        due = (
            self._last_sample_ts is None
            or (frame.timestamp_s - self._last_sample_ts) >= self.min_interval_s
        )
        if not (due or sector_changed or ctx.lap_changed):
            return

        self._last_sample_ts = frame.timestamp_s
        self._last_sector = sector

        snapshot_payload: dict[str, object] = {}
        # standings and session too, so a past session can be played back with every car on the map
        # (standings are about two thirds of a sample's size).
        for key in ("own_car", "fuel", "tyres", "weather", "flags", "session", "standings"):
            domain_obj = getattr(frame, key)
            if domain_obj is not None:
                snapshot_payload[key] = domain_obj.to_dict()

        if not snapshot_payload:
            return

        batch.add(
            """
            INSERT INTO samples (session_id, lap_number, sector, recorded_at, game_time_s, payload)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                ctx.session_id,
                lap_num,
                sector,
                frame.timestamp_s,
                frame.game_time_s,
                json.dumps(snapshot_payload, separators=(",", ":")),
            ),
        )
