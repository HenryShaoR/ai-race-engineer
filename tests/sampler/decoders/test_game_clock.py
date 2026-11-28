"""GameClock: clock tracking, rewind detection and stale-slot filtering."""

from __future__ import annotations

import struct

from racing.common.canonical import NativeCode, NativeEvent
from racing.sampler.buffers.base import RawSlot
from racing.sampler.decoders.components.game_clock import GameClock, SlotTiming


def _timing(_channel: str, data: bytes) -> SlotTiming:
    game_time, frame, overall = struct.unpack("<fII", data)
    return SlotTiming(session_uid="s1", game_time_s=game_time, frame_id=frame, overall_frame_id=overall)


class _Feed:
    def __init__(self) -> None:
        self.clock = GameClock(_timing)
        self.seq = 0
        self.slots: dict[str, RawSlot] = {}

    def __call__(self, channel: str, game_time: float, frame: int, overall: int, events=()):
        self.seq += 1
        self.slots[channel] = RawSlot(channel, struct.pack("<fII", game_time, frame, overall), 0.0, self.seq)
        return self.clock.observe(dict(self.slots), {channel}, list(events))


def test_clock_follows_the_newest_slot() -> None:
    feed = _Feed()
    assert feed("a", 1.0, 10, 10).game_time_s == 1.0
    assert feed("b", 1.5, 15, 15).game_time_s == 1.5
    assert feed("a", 1.6, 16, 16).rewind is None


def test_clock_going_back_is_a_rewind_and_older_slots_are_dropped() -> None:
    feed = _Feed()
    feed("a", 10.0, 100, 100)
    feed("b", 10.5, 101, 101)
    reading = feed("a", 5.0, 50, 102)
    assert reading.rewind is not None
    assert (reading.rewind.from_game_time_s, reading.rewind.to_game_time_s) == (10.5, 5.0)
    assert reading.rewind.source == "clock_regression"
    assert set(reading.valid_slots) == {"a"}  # b is still stamped before the rewind
    assert reading.game_time_s == 5.0


def test_small_step_back_counts_only_after_a_flashback_event() -> None:
    feed = _Feed()
    feed("a", 10.0, 100, 100)
    assert feed("a", 9.9, 101, 101).rewind is None  # jitter, not a rewind
    flashback = NativeEvent(code=NativeCode.FLASHBACK, timestamp_s=0.0)
    reading = feed("a", 9.8, 102, 102, events=[flashback])
    assert reading.rewind is not None and reading.rewind.source == "native_event"
