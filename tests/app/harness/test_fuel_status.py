"""get_fuel_status: race margins and refuelling rules."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.common.canonical import (
    FuelState,
    OwnCarState,
    SessionState,
    SessionType,
)
from racing.common.db import apply_migrations, connect_db
from racing.sampler.games.f1.auto import F1_26_SPEC
from tests.support.fakes import FakeClock
from tests.support.synthetic_session import seed_synthetic_session


class FuelStatusTests(unittest.TestCase):
    def test_f1_26_positive_margin_race_fuel_status_and_subscription(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "f1_26_fuel.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                caps = F1_26_SPEC.build_decoder().capabilities()
                seed_synthetic_session(
                    conn,
                    session_uid="f126-spa-5l",
                    game_id="f1_26",
                    capabilities=caps,
                    updated_at=200.0,
                    session_state=SessionState(
                        game_id="f1_26",
                        session_uid="f126-spa-5l",
                        session_type=SessionType.RACE,
                        track_name="Spa",
                        total_laps=5,
                        track_length_m=7007.0,
                    ),
                    own_car=OwnCarState(
                        position=1,
                        current_lap=1,
                        lap_distance_m=3153.15,
                    ),
                    fuel=FuelState(
                        fuel_in_tank_kg=15.74,
                        fuel_capacity_kg=110.0,
                        fuel_remaining_laps=7.75,
                        fuel_margin_laps=3.20,
                    ),
                )
                clock = FakeClock(initial=200.5)
                with LocalHarness.from_db(conn, clock=clock) as harness:
                    fuel_res = harness.call("get_fuel_status")
                    self.assertTrue(fuel_res.available)
                    assert fuel_res.data is not None
                    self.assertAlmostEqual(fuel_res.data["fuel_remaining_laps"], 7.75, places=2)
                    self.assertAlmostEqual(fuel_res.data["margin_laps"], 3.2, places=2)
                    self.assertEqual(fuel_res.data["margin_laps_provenance"], "native")
                    self.assertIs(fuel_res.data["pit_needed_for_fuel"], False)

                    sub_res = harness.call("subscribe", {"event_type": "low_fuel"})
                    self.assertTrue(sub_res.available)
                    assert sub_res.data is not None
                    self.assertIs(sub_res.data["currently_active"], False)
            finally:
                conn.close()

    def test_negative_margin_fuel_status_respects_f1_no_refueling(self) -> None:
        caps = F1_26_SPEC.build_decoder().capabilities()
        for game_id, expected_refuel, expected_pit_for_fuel in (
            ("f1_26", False, False),
            ("acc", True, True),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / f"{game_id}_neg_fuel.db"
                conn = connect_db(db_path)
                try:
                    apply_migrations(conn)
                    seed_synthetic_session(
                        conn,
                        session_uid=f"{game_id}-neg",
                        game_id=game_id,
                        capabilities=caps,
                        updated_at=200.0,
                        session_state=SessionState(
                            game_id=game_id,
                            session_uid=f"{game_id}-neg",
                            session_type=SessionType.RACE,
                            track_name="Spa",
                            total_laps=10,
                            track_length_m=7004.0,
                        ),
                        own_car=OwnCarState(position=2, current_lap=5, lap_distance_m=1000.0),
                        fuel=FuelState(
                            fuel_in_tank_kg=6.0,
                            fuel_capacity_kg=110.0,
                            fuel_remaining_laps=3.5,
                            fuel_margin_laps=-2.0,
                        ),
                    )
                    clock = FakeClock(initial=200.5)
                    with LocalHarness.from_db(conn, clock=clock) as harness:
                        fuel_res = harness.call("get_fuel_status")
                        self.assertTrue(fuel_res.available)
                        assert fuel_res.data is not None
                        self.assertIs(fuel_res.data["refueling_allowed"], expected_refuel)
                        self.assertIs(fuel_res.data["fuel_saving_needed"], True)
                        self.assertIs(fuel_res.data["pit_needed_for_fuel"], expected_pit_for_fuel)

                        summary_res = harness.call("get_race_summary")
                        self.assertTrue(summary_res.available)
                        assert summary_res.data is not None
                        self.assertIs(summary_res.data["fuel"]["refueling_allowed"], expected_refuel)
                        self.assertIs(summary_res.data["fuel"]["fuel_saving_needed"], True)
                        self.assertIs(summary_res.data["fuel"]["pit_needed_for_fuel"], expected_pit_for_fuel)
                        self.assertIs(summary_res.data["strategy"]["refueling_allowed"], expected_refuel)
                        self.assertIs(summary_res.data["strategy"]["fuel_saving_needed"], True)
                        self.assertIs(summary_res.data["strategy"]["pit_needed_for_fuel"], expected_pit_for_fuel)
                finally:
                    conn.close()
