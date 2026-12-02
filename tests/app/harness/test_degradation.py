"""Derived metrics, partial capabilities, and tools degrading when a domain is missing."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.common.canonical import (
    DriverStanding,
    FuelState,
    OwnCarState,
    Provenance,
    StandingsState,
    TyreCorner,
    TyresState,
)
from racing.common.db import apply_migrations, connect_db
from tests.support.fakes import FakeClock
from tests.support.synthetic_session import seed_synthetic_session


class DegradationTests(unittest.TestCase):
    def test_derived_fuel_and_derived_gaps_and_partial_tyre_capabilities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "partial.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                caps = {
                    "session.session_type": Provenance.NATIVE,
                    "session.track_length_m": Provenance.NATIVE,
                    "own_car.current_lap": Provenance.NATIVE,
                    "own_car.position": Provenance.NATIVE,
                    "own_car.speed_kph": Provenance.NATIVE,
                    "fuel.fuel_in_tank_kg": Provenance.NATIVE,
                    "fuel.fuel_remaining_laps": Provenance.UNAVAILABLE,
                    "tyres.compound": Provenance.NATIVE,
                    "tyres.fl.surface_temp_c": Provenance.NATIVE,
                    "tyres.fl.wear_pct": Provenance.UNAVAILABLE,
                    "tyres.fr.wear_pct": Provenance.UNAVAILABLE,
                    "tyres.rl.wear_pct": Provenance.UNAVAILABLE,
                    "tyres.rr.wear_pct": Provenance.UNAVAILABLE,
                    "standings.entries": Provenance.NATIVE,
                }
                sid = seed_synthetic_session(
                    conn,
                    session_uid="partial-1",
                    game_id="ac",
                    capabilities=caps,
                    updated_at=120.0,
                    own_car=OwnCarState(position=2, current_lap=4, speed_kph=216.0, lap_distance_m=3000.0),
                    fuel=FuelState(fuel_in_tank_kg=25.0, fuel_capacity_kg=80.0, fuel_remaining_laps=None),
                    tyres=TyresState(
                        compound="medium",
                        age_laps=3,
                        fl=TyreCorner(surface_temp_c=88.5),
                        fr=TyreCorner(surface_temp_c=90.0),
                        rl=TyreCorner(surface_temp_c=84.0),
                        rr=TyreCorner(surface_temp_c=85.0),
                    ),
                    standings=StandingsState(
                        player_car_index=1,
                        entries=[
                            DriverStanding(car_index=0, driver_name="Alice", position=1, current_lap=4, lap_distance_m=3350.0, last_lap_ms=140080),
                            DriverStanding(car_index=1, driver_name="Bob", position=2, current_lap=4, lap_distance_m=3000.0, last_lap_ms=139500),
                            DriverStanding(car_index=2, driver_name="Charlie", position=3, current_lap=4, lap_distance_m=2850.0, last_lap_ms=141000),
                        ],
                    ),
                )
                with conn:
                    conn.execute(
                        """
                        INSERT INTO laps (
                            session_id, lap_number, driver_car_index, lap_time_ms,
                            compound, fuel_start_kg, fuel_end_kg, is_valid, recorded_at
                        )
                        VALUES (?, 1, 1, 140000, 'medium', 30.0, 27.5, 1, 105.0),
                               (?, 2, 1, 139500, 'medium', 27.5, 25.0, 1, 115.0)
                        """,
                        (sid, sid),
                    )

                clock = FakeClock(initial=120.5)
                with LocalHarness.from_db(conn, clock=clock) as harness:
                    fuel_res = harness.call("get_fuel_status")
                    self.assertTrue(fuel_res.available)
                    assert fuel_res.data is not None
                    self.assertAlmostEqual(fuel_res.data["burn_per_lap_kg"], 2.5, places=2)
                    self.assertEqual(fuel_res.data["remaining_laps_provenance"], "derived")
                    self.assertAlmostEqual(fuel_res.data["fuel_remaining_laps"], 10.0, places=2)

                    cap_res = harness.call("get_capabilities")
                    self.assertTrue(cap_res.available)
                    assert cap_res.data is not None
                    self.assertIn(
                        "fuel.fuel_remaining_laps",
                        cap_res.data["fields"]["derived"]["fuel"],
                    )

                    tyre_res = harness.call("get_tyre_status")
                    self.assertTrue(tyre_res.available)
                    assert tyre_res.data is not None
                    self.assertEqual(tyre_res.data["corners"]["fl"]["surface_temp_c"], 88.5)
                    self.assertFalse(tyre_res.data["corners"]["fl"]["wear_pct"]["available"])
                    self.assertFalse(tyre_res.data["wear_summary"]["available"])
                    self.assertIn("wear", tyre_res.data["wear_summary"]["reason"].lower())

                    gap_ahead = harness.call("get_gap_to", {"target": "ahead"})
                    self.assertTrue(gap_ahead.available)
                    assert gap_ahead.data is not None
                    self.assertEqual(gap_ahead.data["gap_provenance"], "derived")
                    # 350m ahead at 50.0 m/s (7004 / 140.080) -> 7.0s
                    self.assertAlmostEqual(gap_ahead.data["gap_s"], 7.0, places=2)
                    self.assertEqual(gap_ahead.data["pace_trend"], "faster")

                    lb = harness.call("get_leaderboard")
                    self.assertTrue(lb.available)
                    assert lb.data is not None
                    self.assertEqual(lb.data["entries"][1]["gap_to_leader_provenance"], "derived")
            finally:
                conn.close()

    def test_unavailable_domain_excluded_from_registry_and_summary_degrades_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "minimal.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                caps = {
                    "session.session_type": Provenance.NATIVE,
                    "own_car.position": Provenance.NATIVE,
                    "own_car.current_lap": Provenance.NATIVE,
                    "fuel.fuel_in_tank_kg": Provenance.UNAVAILABLE,
                    "tyres.compound": Provenance.UNAVAILABLE,
                    "standings.entries": Provenance.UNAVAILABLE,
                }
                seed_synthetic_session(
                    conn,
                    capabilities=caps,
                    own_car=OwnCarState(position=5, current_lap=2),
                )
                with LocalHarness.from_db(conn, clock=FakeClock(120.5)) as harness:
                    tool_names = {t["name"] for t in harness.list_tools()}
                    self.assertIn("get_race_summary", tool_names)
                    self.assertNotIn("get_fuel_status", tool_names)
                    self.assertNotIn("get_tyre_status", tool_names)
                    self.assertNotIn("get_leaderboard", tool_names)
                    self.assertNotIn("get_gap_to", tool_names)

                    fuel_call = harness.call("get_fuel_status")
                    self.assertFalse(fuel_call.available)
                    self.assertIn("missing fields", fuel_call.reason or "")

                    unknown_call = harness.call("nonexistent_tool")
                    self.assertFalse(unknown_call.available)

                    summary = harness.call("get_race_summary")
                    self.assertTrue(summary.available)
                    assert summary.data is not None
                    self.assertFalse(summary.data["fuel"]["available"])
                    self.assertFalse(summary.data["tyres"]["available"])
                    self.assertFalse(summary.data["position_and_gaps"]["available"])
            finally:
                conn.close()
