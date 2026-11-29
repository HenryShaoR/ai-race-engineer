"""FlashbackRule: a flashback event when the decoder reports a rewind."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame
from racing.common.events.catalog import EventType
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule


class FlashbackRule(EventRule):
    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        rewind = frame.rewind
        if rewind is None:
            return []
        return [
            EmittedEvent.from_catalog(
                EventType.FLASHBACK,
                lap=frame.own_car.current_lap if frame.own_car is not None else None,
                created_at=frame.timestamp_s,
                dedupe_key=f"flashback:{rewind.to_game_time_s:.3f}",
                payload={
                    "from_game_time_s": round(rewind.from_game_time_s, 3),
                    "to_game_time_s": round(rewind.to_game_time_s, 3),
                    "to_frame_id": rewind.to_frame_id,
                    "source": rewind.source,
                },
            )
        ]
