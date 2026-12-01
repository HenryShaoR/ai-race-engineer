"""PenaltyTracker: per-session baselines and the shared payload shape."""

from __future__ import annotations

from racing.common.canonical import NativeCode, NativeEvent
from racing.common.events.penalties import PenaltyCategory
from racing.sampler.decoders.components.penalties import (
    PenaltyTracker,
    penalty_issued,
    penalty_served,
)


class _CountTracker(PenaltyTracker[int]):
    def __init__(self) -> None:
        super().__init__()
        self.sessions = 0

    def on_new_session(self) -> None:
        self.sessions += 1

    def diff(self, prev: int, curr: int, ts: float) -> list[NativeEvent]:
        if curr > prev:
            return [penalty_issued(ts, penalty="p", infringement="i", category=PenaltyCategory.PENALTY,
                                   summary="s", lap=1)]
        return []


def test_first_state_of_a_session_is_only_a_baseline() -> None:
    tracker = _CountTracker()
    assert tracker.events("a", 2, 1.0) == []  # carried in: not new
    assert [e.code for e in tracker.events("a", 3, 2.0)] == [NativeCode.PENALTY_ISSUED]
    assert tracker.events("b", 5, 3.0) == []  # new session: baseline again
    assert tracker.sessions == 2


def test_payload_shape() -> None:
    issued = penalty_issued(1.0, penalty="stop_go", infringement="x", category=PenaltyCategory.PENALTY,
                            summary="Stop-and-go", lap=4, stop_go_seconds=10)
    assert issued.payload == {"penalty": "stop_go", "infringement": "x", "category": "penalty",
                              "summary": "Stop-and-go", "stop_go_seconds": 10, "is_player": True, "lap": 4}
    served = penalty_served(1.0, drive_through=True)
    assert served.code == NativeCode.DRIVE_THROUGH_SERVED and served.payload == {"is_player": True}
