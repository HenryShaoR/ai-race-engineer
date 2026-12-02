"""GameClock: the simulation clock across slots, and rewind (flashback) detection.

Games whose packets carry a session clock and frame counters (F1) can rewind: a flashback
sends the clock back and the game replays from an earlier frame. ``GameClock`` follows the
newest changed slot's clock, reports a rewind when the clock goes back (or a FLASHBACK native
event is followed by an earlier clock), and filters out slots still stamped with frames from
before the rewind target.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from racing.common.canonical import NativeCode, NativeEvent, RewindInfo
from racing.sampler.buffers.base import RawSlot


@dataclass(frozen=True)
class SlotTiming:
    """Per-slot simulation clock and frame counters extracted from a raw packet header."""

    session_uid: str | None
    game_time_s: float
    frame_id: int | None = None
    overall_frame_id: int | None = None


SlotTimingFn = Callable[[str, bytes], SlotTiming | None]

# A clock that goes back this far (with no newer frame id) is a rewind without a native event.
_REGRESSION_S = 0.5
# After a FLASHBACK event, any step back counts.
_FLASHBACK_REGRESSION_S = 0.05


@dataclass(frozen=True)
class ClockReading:
    """What the clock says about one snapshot."""

    valid_slots: Mapping[str, RawSlot]
    game_time_s: float | None
    rewind: RewindInfo | None


class GameClock:
    """Tracks the game clock from slot headers; see the module docstring."""

    def __init__(self, slot_timing: SlotTimingFn) -> None:
        self._slot_timing = slot_timing
        self._last_session_uid: str | None = None
        self._last_game_time_s: float | None = None
        self._last_frame_id: int | None = None
        self._min_valid_overall_frame: int | None = None
        self._pending_flashback: NativeEvent | None = None

    def observe(
        self, slots: Mapping[str, RawSlot], changed: set[str], events: list[NativeEvent]
    ) -> ClockReading:
        for ev in events:
            if ev.code is NativeCode.FLASHBACK:
                self._pending_flashback = ev

        timings = {ch: t for ch, slot in slots.items() if (t := self._slot_timing(ch, slot.data)) is not None}
        rewind = self._detect_rewind(slots, changed, timings)
        valid = self._valid_slots(slots, timings)
        if rewind is None:
            self._advance(valid, changed, timings)
        return ClockReading(valid_slots=valid, game_time_s=self._last_game_time_s, rewind=rewind)

    # ------------------------------------------------------------------ steps

    def _newest(self, slots: Mapping[str, RawSlot], channels: list[str], timings: dict[str, SlotTiming]) -> SlotTiming:
        return timings[max(channels, key=lambda ch: slots[ch].seq)]

    def _detect_rewind(
        self, slots: Mapping[str, RawSlot], changed: set[str], timings: dict[str, SlotTiming]
    ) -> RewindInfo | None:
        changed_timed = [ch for ch in changed if ch in timings]
        if not changed_timed:
            return None
        nt = self._newest(slots, changed_timed, timings)
        self._observe_session(nt)
        if not self._went_back(nt):
            return None
        rewind = self._rewind_to(nt)
        self._pending_flashback = None
        self._min_valid_overall_frame = nt.overall_frame_id
        self._last_game_time_s = rewind.to_game_time_s
        self._last_frame_id = nt.frame_id
        return rewind

    def _observe_session(self, nt: SlotTiming) -> None:
        """A new session uid forgets the previous session's clock."""
        if nt.session_uid and self._last_session_uid and nt.session_uid != self._last_session_uid:
            self._last_game_time_s = None
            self._last_frame_id = None
            self._min_valid_overall_frame = None
            self._pending_flashback = None
        if nt.session_uid:
            self._last_session_uid = nt.session_uid

    def _went_back(self, nt: SlotTiming) -> bool:
        """The clock regressed on its own, or (after a FLASHBACK event) moved back at all."""
        last_gt, last_fid = self._last_game_time_s, self._last_frame_id
        frame_went_back = nt.frame_id is not None and last_fid is not None and nt.frame_id < last_fid
        clock_regressed = (
            last_gt is not None
            and nt.game_time_s < last_gt - _REGRESSION_S
            and (nt.frame_id is None or last_fid is None or nt.frame_id < last_fid)
        )
        if clock_regressed:
            return True
        return self._pending_flashback is not None and (
            (last_gt is not None and nt.game_time_s < last_gt - _FLASHBACK_REGRESSION_S)
            or frame_went_back
            or (last_gt in (None, 0.0) and nt.game_time_s == 0.0)
        )

    def _rewind_to(self, nt: SlotTiming) -> RewindInfo:
        """Where the rewind lands: the slot's clock, or the FLASHBACK event's target when the clock reads 0."""
        payload = self._pending_flashback.payload if self._pending_flashback is not None else {}
        use_payload = nt.game_time_s <= 0.0
        to_gt = (
            float(payload["flashback_session_time_s"])
            if use_payload and "flashback_session_time_s" in payload
            else nt.game_time_s
        )
        to_fid = (
            int(payload["flashback_frame_identifier"])
            if use_payload and "flashback_frame_identifier" in payload
            else nt.frame_id
        )
        last_gt = self._last_game_time_s
        return RewindInfo(
            from_game_time_s=last_gt if last_gt is not None else nt.game_time_s,
            to_game_time_s=to_gt,
            to_frame_id=to_fid,
            source="native_event" if self._pending_flashback is not None else "clock_regression",
        )

    def _valid_slots(self, slots: Mapping[str, RawSlot], timings: dict[str, SlotTiming]) -> Mapping[str, RawSlot]:
        """After a rewind, drop slots still stamped with frames from before its target."""
        floor = self._min_valid_overall_frame
        if floor is None:
            return slots
        return {
            ch: slot
            for ch, slot in slots.items()
            if ch not in timings or timings[ch].overall_frame_id is None or timings[ch].overall_frame_id >= floor
        }

    def _advance(self, valid: Mapping[str, RawSlot], changed: set[str], timings: dict[str, SlotTiming]) -> None:
        valid_timed = [ch for ch in changed if ch in valid and ch in timings]
        if not valid_timed:
            return
        nt = self._newest(valid, valid_timed, timings)
        # A zero clock while running is a packet sent before the session clock started.
        if not (nt.game_time_s == 0.0 and self._last_game_time_s is not None and self._last_game_time_s > 0.0):
            self._last_game_time_s = nt.game_time_s
        self._last_frame_id = nt.frame_id
