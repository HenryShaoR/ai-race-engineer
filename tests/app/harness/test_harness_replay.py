"""Repositories, services and tools against a replayed F1 session."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from racing.app.harness import Harness, LocalHarness
from racing.app.harness.repositories.sqlite import SqliteRaceRepository
from racing.common.canonical import SessionType
from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.replay import ReplayBuffer
from racing.sampler.games.f1.auto import F1AutoDecoder
from racing.sampler.sampler import Sampler
from tests.support.f1 import build_f1_replay_fixture
from tests.support.fakes import FakeClock


class ReplayBackedHarnessTests(unittest.TestCase):
    def test_repositories_services_and_tools_against_f1_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rec_path = tmp_path / "race.rec"
            db_path = tmp_path / "race.db"
            final_ts = build_f1_replay_fixture(rec_path)

            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                buf = ReplayBuffer(rec_path, speed=0.0)
                sampler = Sampler(
                    buffer=buf,
                    decoder=F1AutoDecoder(),
                    conn=conn,
                    clock=lambda: buf.last_timestamp_s,
                )
                ticks = sampler.run_replay()
                self.assertEqual(ticks, 10)

                repo = SqliteRaceRepository(conn)
                sess = repo.active_session()
                self.assertIsNotNone(sess)
                assert sess is not None
                self.assertEqual(sess.track, "Monza")
                self.assertEqual(sess.session_type, SessionType.RACE)

                laps = repo.laps(n=10, session_id=sess.id)
                self.assertEqual([l.lap_number for l in laps], [1, 2, 3, 4])
                self.assertGreaterEqual(len(repo.samples(limit=50, session_id=sess.id)), 4)

                clock = FakeClock(initial=final_ts + 0.5)
                with LocalHarness.from_db(conn, clock=clock, stale_threshold_s=5.0) as harness:
                    self.assertIsInstance(harness, Harness)
                    tools = harness.list_tools("canonical")
                    tool_names = {t["name"] for t in tools}
                    self.assertIn("get_race_summary", tool_names)
                    self.assertIn("get_tyre_status", tool_names)
                    self.assertIn("get_fuel_status", tool_names)
                    self.assertIn("get_leaderboard", tool_names)
                    self.assertIn("get_gap_to", tool_names)
                    self.assertIn("get_recent_events", tool_names)
                    self.assertIn("get_capabilities", tool_names)

                    fuel_res = harness.call("get_fuel_status")
                    self.assertTrue(fuel_res.available)
                    self.assertAlmostEqual(fuel_res.data_age, 0.5, places=3)
                    assert fuel_res.data is not None
                    self.assertAlmostEqual(fuel_res.data["fuel_in_tank_kg"], 8.0, places=2)
                    # Recent 3-lap window includes Lap 2 (2.1 kg), Lap 3 refuel (skipped), and Lap 4 (17.9 kg) -> avg 10.0 kg across 2 samples
                    self.assertAlmostEqual(fuel_res.data["burn_per_lap_kg"], 10.0, places=2)
                    self.assertEqual(fuel_res.data["burn_sample_laps"], 2)
                    self.assertEqual(fuel_res.data["remaining_laps_provenance"], "native")
                    self.assertAlmostEqual(fuel_res.data["fuel_remaining_laps"], 4.1, places=2)
                    self.assertAlmostEqual(fuel_res.data["margin_laps"], -2.55, places=2)
                    self.assertEqual(fuel_res.data["margin_laps_provenance"], "native")
                    self.assertIs(fuel_res.data["refueling_allowed"], False)
                    self.assertIs(fuel_res.data["fuel_saving_needed"], True)
                    self.assertIs(fuel_res.data["pit_needed_for_fuel"], False)

                    tyre_res = harness.call("get_tyre_status")
                    self.assertTrue(tyre_res.available)
                    assert tyre_res.data is not None
                    self.assertEqual(tyre_res.data["compound"], "soft")
                    self.assertEqual(tyre_res.data["wear_summary"]["max_wear_corner"], "fl")
                    self.assertAlmostEqual(tyre_res.data["wear_summary"]["max_wear_pct"], 19.0, places=2)
                    self.assertGreater(tyre_res.data["wear_summary"]["wear_rate_pct_per_lap"], 3.0)
                    self.assertIsNotNone(tyre_res.data["wear_summary"]["estimated_laps_to_cliff"])

                    gap_ahead = harness.call("get_gap_to", {"target": "ahead"})
                    self.assertTrue(gap_ahead.available)
                    assert gap_ahead.data is not None
                    self.assertEqual(gap_ahead.data["target"]["driver_name"], "Leclerc")
                    self.assertAlmostEqual(gap_ahead.data["gap_s"], 1.6, places=2)
                    self.assertEqual(gap_ahead.data["gap_provenance"], "native")

                    gap_name = harness.call("get_gap_to", {"target": "verstappen"})
                    self.assertTrue(gap_name.available)
                    assert gap_name.data is not None
                    self.assertEqual(gap_name.data["direction"], "behind")
                    self.assertAlmostEqual(gap_name.data["gap_s"], 1.5, places=2)

                    lb = harness.call("get_leaderboard", {"top_n": 2, "around_player": 1})
                    self.assertTrue(lb.available)
                    assert lb.data is not None
                    self.assertEqual(len(lb.data["entries"]), 3)
                    self.assertEqual(lb.data["player_position"], 2)

                    recent = harness.call("get_recent_events", {"n": 10})
                    self.assertTrue(recent.available)
                    assert recent.data is not None
                    ev_types = [e["type"] for e in recent.data["events"]]
                    self.assertIn("yellow_flag", ev_types)
                    self.assertIn("green_flag", ev_types)
                    self.assertIn("low_fuel", ev_types)
                    self.assertIn("pit_entry", ev_types)
                    self.assertIn("pit_exit", ev_types)
                    self.assertIn("race_finished", ev_types)

                    summary = harness.call("get_race_summary")
                    self.assertTrue(summary.available)
                    assert summary.data is not None
                    self.assertEqual(summary.data["session"]["track"], "Monza")
                    self.assertTrue(summary.data["fuel"]["available"])
                    self.assertTrue(summary.data["tyres"]["available"])
                    self.assertTrue(summary.data["position_and_gaps"]["available"])
                    self.assertIn("yellow_flag", summary.data["subscriptions"]["subscribed"])
            finally:
                conn.close()
