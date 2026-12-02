"""get_lap_times: all laps, the last n, sectors and positions."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.common.canonical import Provenance
from racing.common.db import apply_migrations, connect_db
from tests.support.fakes import FakeClock
from tests.support.synthetic_session import seed_synthetic_session


class LapTimesToolTests(unittest.TestCase):
    def test_get_lap_times_all_last_n_sectors_and_positions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lap_tool.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                seed_synthetic_session(
                    conn,
                    capabilities={
                        "session.session_type": Provenance.NATIVE,
                        "own_car.current_lap": Provenance.NATIVE,
                    },
                )
                with LocalHarness.from_db(conn, clock=FakeClock(initial=120.0)) as harness:
                    # 0 laps yet -> available=True with empty list
                    empty_res = harness.call("get_lap_times", {})
                    self.assertTrue(empty_res.available)
                    assert empty_res.data is not None
                    self.assertEqual(empty_res.data["completed_laps"], 0)
                    self.assertEqual(empty_res.data["valid_laps"], 0)
                    self.assertIsNone(empty_res.data["best_lap_time_ms"])
                    self.assertEqual(empty_res.data["laps"], [])

                    with conn:
                        conn.executemany(
                            """
                            INSERT INTO laps (
                                session_id, lap_number, driver_car_index, lap_time_ms,
                                sector1_ms, sector2_ms, sector3_ms, compound,
                                fuel_start_kg, fuel_end_kg, is_valid, recorded_at,
                                completed_game_time_s, position_start, position_end
                            ) VALUES (1, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            [
                                (1, 78432, 26000, 27000, 25432, "soft", 30.0, 28.4, 1, 80.0, 78.4, 12, 10),
                                (2, 76100, 25100, 26000, 25000, "soft", 28.4, 26.8, 0, 156.0, 154.5, 10, 9),
                                (3, 77900, None, None, None, "medium", 26.8, 25.2, 1, 234.0, 232.4, 9, 9),
                                (4, 58432, 19000, 20000, 19432, "medium", 25.2, 23.7, 1, 293.0, 291.0, 9, 7),
                            ],
                        )

                    all_res = harness.call("get_lap_times", {})
                    self.assertTrue(all_res.available)
                    assert all_res.data is not None
                    self.assertEqual(all_res.data["completed_laps"], 4)
                    self.assertEqual(all_res.data["valid_laps"], 3)
                    self.assertEqual(all_res.data["best_lap_number"], 4)
                    self.assertEqual(all_res.data["best_lap_time_ms"], 58432)
                    self.assertEqual(all_res.data["best_lap_time"], "58.432")
                    laps = all_res.data["laps"]
                    self.assertEqual([l["lap_number"] for l in laps], [1, 2, 3, 4])

                    self.assertEqual(laps[0]["lap_time"], "1:18.432")
                    self.assertEqual(laps[0]["position_delta"], 2)
                    self.assertAlmostEqual(laps[0]["fuel_used_kg"], 1.6, places=3)
                    self.assertFalse(laps[0]["is_personal_best"])
                    self.assertEqual(laps[0]["delta_to_best_ms"], 78432 - 58432)
                    self.assertIn("sectors", laps[0])
                    self.assertEqual(laps[0]["sectors"]["sector1"], "26.000")

                    # Invalid lap 2 stays faster in raw ms but is NOT session personal best
                    self.assertFalse(laps[1]["is_valid"])
                    self.assertFalse(laps[1]["is_personal_best"])

                    # Lap 3 has no sectors -> omits "sectors" key cleanly
                    self.assertNotIn("sectors", laps[2])
                    self.assertEqual(laps[2]["position_delta"], 0)
                    self.assertEqual(laps[2]["delta_to_prev_ms"], 77900 - 76100)

                    # Lap 4 is PB
                    self.assertTrue(laps[3]["is_personal_best"])
                    self.assertEqual(laps[3]["delta_to_best_ms"], 0)
                    self.assertEqual(laps[3]["delta_to_prev_ms"], 58432 - 77900)

                    # last_n slices output while preserving session-wide PB & deltas
                    tail_res = harness.call("get_lap_times", {"last_n": 2})
                    self.assertTrue(tail_res.available)
                    assert tail_res.data is not None
                    self.assertEqual(tail_res.data["completed_laps"], 4)
                    self.assertEqual([l["lap_number"] for l in tail_res.data["laps"]], [3, 4])
                    self.assertEqual(tail_res.data["laps"][0]["delta_to_prev_ms"], 77900 - 76100)

                    # Invalid last_n arguments -> unavailable
                    for bad in (0, -1, True, "2"):
                        bad_res = harness.call("get_lap_times", {"last_n": bad})
                        self.assertFalse(bad_res.available)
            finally:
                conn.close()
