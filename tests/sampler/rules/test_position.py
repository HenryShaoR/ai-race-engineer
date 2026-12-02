"""PositionRule: debouncing, pit suppression, neighbours and rewinds."""

from __future__ import annotations

import unittest

from racing.common.canonical import (
    CanonicalFrame,
    DriverStanding,
    OwnCarState,
    RewindInfo,
    SessionState,
    StandingsState,
)
from racing.sampler.context import ContextTracker
from racing.sampler.rules.position import PositionRule


class PositionRuleTests(unittest.TestCase):
    def test_position_rule_debounce_pit_suppression_neighbors_and_rewind(self) -> None:
        rule = PositionRule(stable_duration_s=2.0)
        tracker = ContextTracker()
        sess = SessionState(game_id="f1_25", session_uid="pos-1")

        def _standings(pos: int) -> StandingsState:
            entries = [
                DriverStanding(car_index=1, driver_name="RivalAhead", position=pos - 1, current_lap=4, gap_to_car_ahead_s=1.0),
                DriverStanding(car_index=0, driver_name="Player", position=pos, current_lap=4, gap_to_car_ahead_s=0.45),
                DriverStanding(car_index=2, driver_name="RivalBehind", position=pos + 1, current_lap=4, gap_to_car_ahead_s=0.80),
            ]
            return StandingsState(player_car_index=0, entries=[e for e in entries if e.position >= 1])

        def _eval(
            ts: float,
            pos: int,
            *,
            in_pits: bool = False,
            lap: int = 4,
            rewind_to: float | None = None,
        ) -> list[object]:
            frame = CanonicalFrame(
                timestamp_s=ts,
                game_time_s=ts,
                session=sess,
                own_car=OwnCarState(current_lap=lap, position=pos, in_pits=in_pits),
                standings=_standings(pos),
                rewind=(
                    RewindInfo(from_game_time_s=ts, to_game_time_s=rewind_to)
                    if rewind_to is not None
                    else None
                ),
            )
            return rule.observe(frame, tracker.update(frame))

        # Baseline established at P10
        self.assertEqual(_eval(1.0, 10), [])
        # Side-by-side flicker P10 -> P9 (for 1.0s) -> P10 -> emits nothing
        self.assertEqual(_eval(2.0, 9), [])
        self.assertEqual(_eval(3.0, 10), [])

        # Multi-car start: P10 -> P8 (1.0s) -> P6, then hold P6 for >= 2.0s -> single net event 10 -> 6
        self.assertEqual(_eval(4.0, 8), [])
        self.assertEqual(_eval(5.0, 6), [])
        self.assertEqual(_eval(6.9, 6), [])
        evs = _eval(7.05, 6)
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assertEqual(ev.event_type, "position_changed")
        self.assertEqual(ev.payload["previous_position"], 10)
        self.assertEqual(ev.payload["new_position"], 6)
        self.assertEqual(ev.payload["delta"], 4)
        self.assertIs(ev.payload["after_pit_stop"], False)
        self.assertEqual(ev.payload["car_ahead"]["driver_name"], "RivalAhead")
        self.assertEqual(ev.payload["car_behind"]["driver_name"], "RivalBehind")

        # Pit stop: position drops while in_pits=True emit nothing until 2.0s after pit exit
        self.assertEqual(_eval(10.0, 8, in_pits=True), [])
        self.assertEqual(_eval(15.0, 11, in_pits=True), [])
        self.assertEqual(_eval(20.0, 11, in_pits=False), [])
        self.assertEqual(_eval(21.9, 11, in_pits=False), [])
        pit_evs = _eval(22.1, 11, in_pits=False)
        self.assertEqual(len(pit_evs), 1)
        self.assertEqual(pit_evs[0].payload["previous_position"], 6)
        self.assertEqual(pit_evs[0].payload["new_position"], 11)
        self.assertEqual(pit_evs[0].payload["delta"], -5)
        self.assertIs(pit_evs[0].payload["after_pit_stop"], True)

        # Flashback rewind keeps confirmed baseline (P11) and flags any post-rewind change with after_flashback=True
        self.assertEqual(_eval(25.0, 8, rewind_to=18.0), [])
        self.assertEqual(_eval(26.5, 8), [])
        fb_evs = _eval(27.2, 8)
        self.assertEqual(len(fb_evs), 1)
        self.assertEqual(fb_evs[0].payload["previous_position"], 11)
        self.assertEqual(fb_evs[0].payload["new_position"], 8)
        self.assertIs(fb_evs[0].payload["after_flashback"], True)

        # Returning to same confirmed pos (P8) on rewind emits nothing and clears _after_flashback
        self.assertEqual(_eval(30.0, 8, rewind_to=28.0), [])
        self.assertEqual(_eval(33.0, 8), [])
