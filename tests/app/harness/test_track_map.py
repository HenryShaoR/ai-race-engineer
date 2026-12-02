"""get_track_map: traffic around the lap, lapped cars and hazards."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.common.canonical import (
    DriverStanding,
    FlagsState,
    FlagType,
    MarshalZone,
    OwnCarState,
    Provenance,
    SafetyCarStatus,
    SessionState,
    SessionType,
    StandingsState,
)
from racing.common.db import apply_migrations, connect_db
from tests.support.fakes import FakeClock
from tests.support.synthetic_session import seed_synthetic_session


class TrackMapToolTests(unittest.TestCase):
    def test_track_map_traffic_wraparound_lapped_cars_and_hazards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "track_map.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                seed_synthetic_session(
                    conn,
                    game_id="f1_25",
                    capabilities={
                        "session.session_type": Provenance.NATIVE,
                        "standings.entries": Provenance.NATIVE,
                    },
                )
                sess_state = SessionState(
                    game_id="f1_25",
                    session_uid="tm-1",
                    session_type=SessionType.RACE,
                    track_name="Silverstone",
                    total_laps=20,
                    track_length_m=6000.0,
                )
                own_state = OwnCarState(
                    position=5,
                    current_lap=10,
                    lap_distance_m=5700.0,
                    sector=3,
                    speed_kph=280.0,
                    in_pits=False,
                )
                entries = [
                    # Rival directly ahead across the start/finish line (lap 11, 50m -> +350m ahead, racing_ahead!)
                    DriverStanding(car_index=1, driver_name="P4AcrossLine", position=4, current_lap=11, lap_distance_m=50.0, last_lap_ms=90000, sector=1, tyre_compound="medium"),
                    # Pit-lane car physically 30m ahead -> must be skipped by physical_ahead
                    DriverStanding(car_index=2, driver_name="PitCar", position=6, current_lap=10, lap_distance_m=5730.0, sector=3, in_pits=True, tyre_compound="hard"),
                    # Lapped backmarker physically 120m ahead -> physical_ahead!
                    DriverStanding(car_index=3, driver_name="Backmarker", position=18, current_lap=9, lap_distance_m=5820.0, sector=3, tyre_compound="soft"),
                    # Player at P5, lap 10, 5700m
                    DriverStanding(car_index=0, driver_name="Player", position=5, current_lap=10, lap_distance_m=5700.0, last_lap_ms=90000, sector=3, tyre_compound="medium"),
                    # Leader 90m physically behind player -> lapping_player!
                    DriverStanding(car_index=4, driver_name="LeaderLapping", position=1, current_lap=11, lap_distance_m=5610.0, last_lap_ms=88000, sector=3, tyre_compound="soft"),
                    # Far rival behind on same lap
                    DriverStanding(car_index=5, driver_name="RivalP7", position=7, current_lap=10, lap_distance_m=4200.0, sector=3, tyre_compound="hard"),
                ]
                standings = StandingsState(player_car_index=0, entries=entries)
                flags = FlagsState(
                    flag=FlagType.YELLOW,
                    safety_car=SafetyCarStatus.NONE,
                    sector_flags=(FlagType.YELLOW, FlagType.GREEN, FlagType.YELLOW),
                    marshal_zones=[
                        MarshalZone(start_frac=0.0, flag=FlagType.GREEN),
                        MarshalZone(start_frac=0.10, flag=FlagType.YELLOW),  # 600m..1800m -> 900m ahead of 5700m!
                        MarshalZone(start_frac=0.30, flag=FlagType.GREEN),
                        MarshalZone(start_frac=0.90, flag=FlagType.YELLOW),  # 5400m..6000m -> player is IN ZONE (5700m)
                    ],
                )
                with conn:
                    for dom, payload in (
                        ("session", sess_state.to_dict()),
                        ("own_car", own_state.to_dict()),
                        ("standings", standings.to_dict()),
                        ("flags", flags.to_dict()),
                    ):
                        conn.execute(
                            "INSERT OR REPLACE INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (1, ?, ?, 120.0, 1)",
                            (dom, json.dumps(payload)),
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) VALUES (1, 120.0, 'f1_25', 'running')"
                    )

                with LocalHarness.from_db(conn, clock=FakeClock(initial=120.5)) as harness:
                    res = harness.call("get_track_map", {})
                    self.assertTrue(res.available)
                    assert res.data is not None
                    self.assertEqual(res.data["track_name"], "Silverstone")
                    self.assertEqual(res.data["player"]["lap_pct"], 95.0)
                    self.assertEqual(res.data["player"]["sector"], 3)

                    pa = res.data["physical_ahead"]
                    self.assertIsNotNone(pa)
                    self.assertEqual(pa["driver_name"], "Backmarker")
                    self.assertEqual(pa["distance_m"], 120.0)
                    self.assertEqual(pa["relation"], "lapped_car")
                    self.assertIs(pa["is_lapped_car"], True)
                    self.assertIs(pa["is_lapping_player"], False)

                    pb = res.data["physical_behind"]
                    self.assertIsNotNone(pb)
                    self.assertEqual(pb["driver_name"], "LeaderLapping")
                    self.assertEqual(pb["distance_m"], 90.0)
                    self.assertEqual(pb["relation"], "lapping_player")
                    self.assertIs(pb["is_lapping_player"], True)

                    by_name = {c["driver_name"]: c for c in res.data["cars"]}
                    self.assertEqual(len(by_name), 6)
                    self.assertEqual(by_name["P4AcrossLine"]["relation"], "racing_ahead")
                    self.assertAlmostEqual(by_name["P4AcrossLine"]["signed_distance_m"], 350.0, places=1)
                    self.assertIs(by_name["PitCar"]["in_pits"], True)

                    hazards = res.data["active_hazards"]
                    self.assertEqual(len(hazards), 2)
                    self.assertIs(hazards[0]["in_zone"], True)
                    self.assertEqual(hazards[0]["distance_ahead_m"], 0.0)
                    self.assertEqual(hazards[0]["zone_index"], 4)
                    self.assertIs(hazards[1]["in_zone"], False)
                    self.assertEqual(hazards[1]["distance_ahead_m"], 900.0)

                    # nearby_only excludes PitCar & trims to nearby on-track window around player
                    near_res = harness.call("get_track_map", {"nearby_only": True})
                    self.assertTrue(near_res.available)
                    assert near_res.data is not None
                    near_names = [c["driver_name"] for c in near_res.data["cars"]]
                    self.assertNotIn("PitCar", near_names)
                    self.assertIn("Backmarker", near_names)
                    self.assertIn("LeaderLapping", near_names)

                    # Fallback to sector_flags when marshal_zones is empty
                    no_zones_flags = FlagsState(
                        flag=FlagType.YELLOW,
                        sector_flags=(FlagType.NONE, FlagType.YELLOW, FlagType.NONE),
                        marshal_zones=[],
                    )
                    with conn:
                        conn.execute(
                            "UPDATE current_state SET payload = ? WHERE session_id = 1 AND domain = 'flags'",
                            (json.dumps(no_zones_flags.to_dict()),),
                        )
                    fb_res = harness.call("get_track_map", {})
                    self.assertTrue(fb_res.available)
                    assert fb_res.data is not None
                    self.assertEqual(len(fb_res.data["active_hazards"]), 1)
                    self.assertIsNone(fb_res.data["active_hazards"][0]["zone_index"])
                    self.assertEqual(fb_res.data["active_hazards"][0]["sector"], 2)
                    self.assertAlmostEqual(fb_res.data["active_hazards"][0]["distance_ahead_m"], 2300.0, places=1)
            finally:
                conn.close()
