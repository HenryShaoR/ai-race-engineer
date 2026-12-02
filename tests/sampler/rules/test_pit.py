"""PitRule: entry and exit payloads, and rewinds."""

from __future__ import annotations

import unittest

from racing.common.canonical import (
    CanonicalFrame,
    DriverStanding,
    FuelState,
    OwnCarState,
    RewindInfo,
    SessionState,
    SessionType,
    StandingsState,
    TyreCorner,
    TyresState,
)
from racing.sampler.context import ContextTracker
from racing.sampler.rules.pit import PitRule


class PitRuleTests(unittest.TestCase):
    def test_pit_rule_entry_exit_payloads_and_rewind(self) -> None:
        rule = PitRule()
        tracker = ContextTracker()
        sess = SessionState(
            game_id="f1_25",
            session_uid="pit-rule-1",
            session_type=SessionType.RACE,
            total_laps=20,
        )

        def _eval(
            ts: float,
            *,
            in_pits: bool,
            lap: int,
            pos: int,
            compound: str,
            age_laps: int,
            max_wear_pct: float,
            pit_stops: int,
            fuel_rem_laps: float,
            wing_fl: float = 0.0,
            rewind_to: float | None = None,
        ) -> list[object]:
            standings = StandingsState(
                player_car_index=0,
                entries=[
                    DriverStanding(
                        car_index=1,
                        driver_name="AheadCar",
                        position=pos - 1,
                        current_lap=lap,
                        gap_to_car_ahead_s=1.0,
                    ),
                    DriverStanding(
                        car_index=0,
                        driver_name="Player",
                        position=pos,
                        current_lap=lap,
                        gap_to_car_ahead_s=2.4,
                        in_pits=in_pits,
                        pit_stops=pit_stops,
                    ),
                    DriverStanding(
                        car_index=2,
                        driver_name="BehindCar",
                        position=pos + 1,
                        current_lap=lap,
                        gap_to_car_ahead_s=1.8,
                    ),
                ],
            )
            frame = CanonicalFrame(
                timestamp_s=ts,
                game_time_s=ts,
                session=sess,
                own_car=OwnCarState(
                    current_lap=lap,
                    position=pos,
                    in_pits=in_pits,
                    wing_damage_fl_pct=wing_fl,
                    wing_damage_fr_pct=0.0,
                ),
                tyres=TyresState(
                    compound=compound,
                    visual_compound=compound,
                    age_laps=age_laps,
                    fl=TyreCorner(wear_pct=max_wear_pct),
                    fr=TyreCorner(wear_pct=max_wear_pct - 2.0),
                    rl=TyreCorner(wear_pct=max_wear_pct - 4.0),
                    rr=TyreCorner(wear_pct=max_wear_pct - 4.0),
                ),
                fuel=FuelState(fuel_in_tank_kg=22.0, fuel_remaining_laps=fuel_rem_laps),
                standings=standings,
                rewind=(
                    RewindInfo(from_game_time_s=ts, to_game_time_s=rewind_to)
                    if rewind_to is not None
                    else None
                ),
            )
            return rule.observe(frame, tracker.update(frame))

        # Initial tick starting in pits emits nothing (no False -> True transition)
        self.assertEqual(
            _eval(
                1.0,
                in_pits=True,
                lap=1,
                pos=5,
                compound="soft",
                age_laps=0,
                max_wear_pct=0.0,
                pit_stops=0,
                fuel_rem_laps=18.0,
            ),
            [],
        )
        # Rewind clears prev_frame so post-rewind initial in_pits=True also emits nothing
        self.assertEqual(
            _eval(
                2.0,
                in_pits=True,
                lap=1,
                pos=5,
                compound="soft",
                age_laps=0,
                max_wear_pct=0.0,
                pit_stops=0,
                fuel_rem_laps=18.0,
                rewind_to=0.5,
            ),
            [],
        )
        # Transition True -> False without having seen entry emits pit_exit with no entry-only fields
        ex_no_entry = _eval(
            3.0,
            in_pits=False,
            lap=1,
            pos=4,
            compound="soft",
            age_laps=0,
            max_wear_pct=1.0,
            pit_stops=0,
            fuel_rem_laps=18.0,
        )
        self.assertEqual(len(ex_no_entry), 1)
        self.assertEqual(ex_no_entry[0].event_type, "pit_exit")
        self.assertNotIn("pit_lane_duration_s", ex_no_entry[0].payload)
        self.assertNotIn("position_before_pit", ex_no_entry[0].payload)

        # Rewind clears prev_frame and PitRule state cleanly
        self.assertEqual(
            _eval(
                4.0,
                in_pits=False,
                lap=10,
                pos=4,
                compound="soft",
                age_laps=9,
                max_wear_pct=52.34,
                pit_stops=0,
                fuel_rem_laps=10.5,
                rewind_to=3.0,
            ),
            [],
        )
        entry_evs = _eval(
            5.0,
            in_pits=True,
            lap=10,
            pos=4,
            compound="soft",
            age_laps=9,
            max_wear_pct=52.34,
            pit_stops=0,
            fuel_rem_laps=10.5,
            wing_fl=12.5,
        )
        self.assertEqual(len(entry_evs), 1)
        ev_in = entry_evs[0]
        self.assertEqual(ev_in.event_type, "pit_entry")
        self.assertEqual(ev_in.payload["lap"], 10)
        self.assertEqual(ev_in.payload["position"], 4)
        self.assertEqual(ev_in.payload["laps_remaining"], 10)
        self.assertEqual(ev_in.payload["tyres"], {"compound": "soft", "age_laps": 9, "max_wear_pct": 52.3})
        self.assertAlmostEqual(ev_in.payload["wing_damage_fl_pct"], 12.5, places=1)
        self.assertNotIn("wing_damage_fr_pct", ev_in.payload)

        # Staying in pits emits nothing
        self.assertEqual(
            _eval(
                15.0,
                in_pits=True,
                lap=10,
                pos=7,
                compound="medium",
                age_laps=0,
                max_wear_pct=0.0,
                pit_stops=1,
                fuel_rem_laps=10.4,
            ),
            [],
        )

        # Exiting pit lane emits pit_exit with compound swap, position delta, duration, neighbors, strategy
        exit_evs = _eval(
            26.4,
            in_pits=False,
            lap=11,
            pos=9,
            compound="medium",
            age_laps=0,
            max_wear_pct=0.2,
            pit_stops=1,
            fuel_rem_laps=10.3,
        )
        self.assertEqual(len(exit_evs), 1)
        ev_out = exit_evs[0]
        self.assertEqual(ev_out.event_type, "pit_exit")
        self.assertEqual(ev_out.payload["lap"], 11)
        self.assertEqual(ev_out.payload["position"], 9)
        self.assertEqual(ev_out.payload["position_before_pit"], 4)
        self.assertEqual(ev_out.payload["position_delta"], -5)
        self.assertAlmostEqual(ev_out.payload["pit_lane_duration_s"], 21.4, places=1)
        self.assertEqual(ev_out.payload["pit_stops"], 1)
        self.assertEqual(ev_out.payload["laps_remaining"], 9)
        self.assertEqual(ev_out.payload["previous_compound"], "soft")
        self.assertIs(ev_out.payload["tyre_changed"], True)
        self.assertEqual(ev_out.payload["tyres"], {"compound": "medium", "age_laps": 0, "max_wear_pct": 0.2})
        self.assertEqual(ev_out.payload["car_ahead"]["driver_name"], "AheadCar")
        self.assertEqual(ev_out.payload["car_behind"]["driver_name"], "BehindCar")
