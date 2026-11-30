"""Safety car phases: deployed (full or VSC), in this lap, and back to racing (a restart green)."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame, FlagsState, FlagType, OwnCarState, SafetyCarStatus
from racing.sampler.context import ContextTracker
from racing.sampler.rules.flags import FlagRule

FULL, VSC, NONE = SafetyCarStatus.FULL, SafetyCarStatus.VIRTUAL, SafetyCarStatus.NONE


class _Race:
    def __init__(self) -> None:
        self.rule = FlagRule(debounce_samples=2, clear_hold_s=3.0)
        self.tracker = ContextTracker()
        self.ts = 0.0

    def run(self, sc: SafetyCarStatus, *, ending: bool = False, flag: FlagType = FlagType.GREEN,
            lap: int = 5, ticks: int = 3) -> list[tuple[str, dict]]:
        out = []
        for _ in range(ticks):
            self.ts += 0.5
            frame = CanonicalFrame(timestamp_s=self.ts, own_car=OwnCarState(current_lap=lap),
                                   flags=FlagsState(flag=flag, safety_car=sc, safety_car_ending=ending))
            out += [(e.event_type, e.payload) for e in self.rule.observe(frame, self.tracker.update(frame))]
        return out


def test_vsc_deploy_ending_and_restart() -> None:
    race = _Race()
    assert race.run(NONE) == []
    assert race.run(VSC) == [("safety_car", {"status": "vsc", "active": True})]
    assert race.run(VSC, ending=True) == [("safety_car", {"status": "ending", "previous": "vsc", "active": True})]
    assert race.run(VSC, ending=True, ticks=10) == []  # warned once
    restart = race.run(NONE)
    assert restart == [("green_flag", {"cleared": "vsc", "restart": True})]


def test_a_second_safety_car_is_warned_again() -> None:
    race = _Race()
    race.run(FULL)
    race.run(FULL, ending=True)
    race.run(NONE)
    assert race.run(FULL, lap=9) == [("safety_car", {"status": "sc", "active": True})]
    assert race.run(FULL, ending=True, lap=9) == [
        ("safety_car", {"status": "ending", "previous": "sc", "active": True})]


def test_the_restart_green_is_the_only_green_when_the_caution_yellow_clears() -> None:
    race = _Race()
    race.run(NONE)
    events = race.run(FULL, flag=FlagType.YELLOW)
    assert [t for t, _ in events] == ["yellow_flag", "safety_car"]
    events = race.run(NONE, flag=FlagType.YELLOW)  # the car is in; the yellow is still shown
    assert [t for t, _ in events] == ["green_flag"]
    assert race.run(NONE, flag=FlagType.GREEN, ticks=20) == []  # no second "green" after the hold
    # a later, unrelated yellow still clears with its own green
    race.run(NONE, flag=FlagType.YELLOW)
    assert [t for t, _ in race.run(NONE, flag=FlagType.GREEN, ticks=20)] == ["green_flag"]
