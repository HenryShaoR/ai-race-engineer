"""CurrentStateSink: upserts latest state per canonical domain."""

from __future__ import annotations

import json

from racing.common.canonical import CanonicalFrame, DomainName
from racing.sampler.context import FrameContext
from racing.sampler.sinks.base import Sink, WriteBatch


class CurrentStateSink(Sink):
    """Upserts the latest JSON payload per populated canonical domain at a bounded cadence."""

    def __init__(self, min_interval_s: float = 0.05) -> None:
        self.min_interval_s = float(min_interval_s)
        self._last_write_ts: float | None = None
        self._seq = 0

    def on_frame(
        self,
        frame: CanonicalFrame,
        ctx: FrameContext,
        batch: WriteBatch,
    ) -> None:
        if ctx.session_id is None:
            return
        if (
            not ctx.session_changed
            and not ctx.lap_changed
            and self._last_write_ts is not None
            and (frame.timestamp_s - self._last_write_ts) < self.min_interval_s
        ):
            return

        self._last_write_ts = frame.timestamp_s
        self._seq += 1

        for domain in DomainName:
            domain_obj = getattr(frame, domain.value)
            if domain_obj is None:
                continue
            payload = json.dumps(domain_obj.to_dict(), separators=(",", ":"))
            updated_at = frame.freshness.get(domain.value, frame.timestamp_s)
            batch.add(
                """
                INSERT INTO current_state (session_id, domain, payload, updated_at, seq)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (session_id, domain) DO UPDATE SET
                    payload    = excluded.payload,
                    updated_at = excluded.updated_at,
                    seq        = excluded.seq
                """,
                (ctx.session_id, domain.value, payload, updated_at, self._seq),
            )
