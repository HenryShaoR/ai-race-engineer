"""racing-simulate-db: rebuilding a race database stage by stage."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.devtools.simulate_db import IncrementalDbSimulator
from racing.devtools.simulate_db import main as simulate_db_cli
from tests.support.five_lap_race import build_five_lap_race_db


class SimulateDbTests(unittest.TestCase):
    def test_incremental_simulation_across_full_race_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_db = tmp_path / "src_5laps.db"
            sim_db = tmp_path / "sim_5laps.db"
            build_five_lap_race_db(src_db)

            with IncrementalDbSimulator(src_db, sim_db) as sim:
                with LocalHarness.from_db(
                    sim.conn,
                    clock=sim.clock,
                    initial_cursor=0,
                    stale_threshold_s=5.0,
                    heartbeat_timeout_s=5.0,
                ) as harness:
                    # Stage 0 (pre-session, t=5.0s): empty DB
                    sim.set_clock(5.0)
                    self.assertEqual(len(harness.list_tools()), 15)
                    pre_sum = harness.call("get_race_summary")
                    self.assertFalse(pre_sum.available)
                    self.assertIn("No active telemetry session", pre_sum.reason or "")
                    self.assertFalse(harness.call("get_fuel_status").available)
                    self.assertEqual(harness.poll_events(), [])

                    # Stage 1 (Lap 1 early, t=45.0s): low_fuel emitted; 0 completed laps
                    sim.advance_to(45.0)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["low_fuel"])
                    self.assertEqual(harness.poll_events(), [])
                    fuel_s1 = harness.call("get_fuel_status")
                    self.assertTrue(fuel_s1.available)
                    assert fuel_s1.data is not None
                    self.assertEqual(fuel_s1.data["burn_sample_laps"], 0)
                    tyre_s1 = harness.call("get_tyre_status")
                    self.assertTrue(tyre_s1.available)
                    assert tyre_s1.data is not None
                    self.assertEqual(tyre_s1.data["age_laps"], 0)

                    # Stage 2 (Lap 1 incident, t=70.0s): P16 under yellow flag + mute flashbacks for 3 laps
                    sim.advance_to(70.0)
                    self.assertEqual(
                        [ev.type for ev in harness.poll_events()],
                        ["flashback", "yellow_flag"],
                    )
                    gap_a = harness.call("get_gap_to", {"target": "ahead"})
                    gap_b = harness.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_a.available and gap_b.available)
                    assert gap_a.data is not None and gap_b.data is not None
                    self.assertEqual(gap_a.data["target"]["position"], 15)
                    self.assertEqual(gap_b.data["target"]["position"], 17)

                    lb = harness.call("get_leaderboard", {"top_n": 3, "around_player": 1})
                    self.assertTrue(lb.available)
                    assert lb.data is not None
                    self.assertEqual(
                        [e["position"] for e in lb.data["entries"]],
                        [1, 2, 3, 15, 16, 17],
                    )

                    sub_y = harness.call("subscribe", {"event_type": "yellow_flag"})
                    self.assertTrue(sub_y.available)
                    assert sub_y.data is not None
                    self.assertTrue(sub_y.data["currently_active"])

                    mute_fb = harness.call("mute_for", {"event_type": "flashback", "laps": 3})
                    self.assertTrue(mute_fb.available)
                    assert mute_fb.data is not None
                    self.assertEqual(mute_fb.data["muted_until_lap"], 4)

                    # Stage 3 (Lap 2, t=158.0s): Lap 1 completed (1.60 kg/lap); P2; DRS enabled
                    sim.advance_to(158.0)
                    fuel_s3 = harness.call("get_fuel_status")
                    self.assertTrue(fuel_s3.available)
                    assert fuel_s3.data is not None
                    self.assertEqual(fuel_s3.data["burn_sample_laps"], 1)
                    self.assertAlmostEqual(fuel_s3.data["burn_per_lap_kg"], 1.6, places=3)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["drs_state_changed"])

                    # Stage 4 (Lap 3, t=345.0s): Laps 1-2 completed; Lap 3 flashback muted by EventFeed
                    sim.advance_to(345.0)
                    self.assertEqual(harness.poll_events(), [])
                    recent_fb_s4 = harness.call("get_recent_events", {"n": 20, "types": ["flashback"]})
                    self.assertTrue(recent_fb_s4.available)
                    assert recent_fb_s4.data is not None
                    self.assertEqual(recent_fb_s4.data["count"], 2)

                    fuel_s4 = harness.call("get_fuel_status")
                    self.assertTrue(fuel_s4.available)
                    assert fuel_s4.data is not None
                    self.assertAlmostEqual(fuel_s4.data["burn_per_lap_kg"], 1.6, places=3)

                    tyre_s4 = harness.call("get_tyre_status")
                    self.assertTrue(tyre_s4.available)
                    assert tyre_s4.data is not None
                    self.assertEqual(tyre_s4.data["lap"], 3)
                    self.assertGreater(tyre_s4.data["wear_summary"]["wear_rate_pct_per_lap"], 1.8)

                    # Stage 5 (Mid-Lap 4, t=465.0s): mute expires at lap 4 -> flashback delivered
                    sim.advance_to(465.0)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["flashback"])
                    recent_fb_s5 = harness.call("get_recent_events", {"n": 20, "types": ["flashback"]})
                    self.assertTrue(recent_fb_s5.available)
                    assert recent_fb_s5.data is not None
                    self.assertEqual(recent_fb_s5.data["count"], 3)

                    ev_types = harness.call("get_event_types")
                    self.assertTrue(ev_types.available)
                    assert ev_types.data is not None
                    by_type = {e["event_type"]: e for e in ev_types.data["event_types"]}
                    self.assertFalse(by_type["flashback"]["currently_muted"])

                    # Stage 6 (Telemetry stall, +7.0s): synthesized telemetry_lost and stale summary
                    sim.advance_clock_only(7.0)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["telemetry_lost"])
                    stalled_sum = harness.call("get_race_summary")
                    self.assertTrue(stalled_sum.available)
                    assert stalled_sum.data is not None
                    self.assertTrue(stalled_sum.data["telemetry"]["telemetry_stale"])
                    self.assertGreater(stalled_sum.data_age or 0.0, 5.0)

                    # Stage 7 (Recovery & Chequered Flag, t=620.0s + finish_session)
                    sim.advance_to(620.0)
                    self.assertEqual([ev.type for ev in harness.poll_events()], ["race_finished"])
                    fuel_s7 = harness.call("get_fuel_status")
                    self.assertTrue(fuel_s7.available)
                    assert fuel_s7.data is not None
                    self.assertFalse(fuel_s7.data["telemetry"]["telemetry_stale"])
                    self.assertAlmostEqual(fuel_s7.data["burn_per_lap_kg"], 1.6, places=3)
                    self.assertEqual(fuel_s7.data["race_laps_remaining"], 0.0)

                    gap_end = harness.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_end.available)
                    assert gap_end.data is not None
                    self.assertEqual(gap_end.data["target"]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(gap_end.data["gap_s"], 19.5, places=3)

                    sim.finish_session()
                    cap_end = harness.call("get_capabilities")
                    self.assertTrue(cap_end.available)
                    assert cap_end.data is not None
                    self.assertEqual(cap_end.data["telemetry"]["heartbeat_status"], "stopped")

    def test_simulate_db_cli_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_db = tmp_path / "src_5laps.db"
            out_db = tmp_path / "sim_out.db"
            build_five_lap_race_db(src_db)

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = simulate_db_cli([str(src_db), "--out", str(out_db), "--json"])
            self.assertEqual(rc, 0)
            report = json.loads(stdout.getvalue())
            stages = {s["stage"]: s for s in report["stages"]}
            self.assertFalse(stages["pre_session"]["tools"]["get_race_summary"]["available"])
            self.assertTrue(stages["lap1_start"]["tools"]["get_fuel_status"]["available"])
            self.assertIn("telemetry_lost", stages["telemetry_stall"]["polled_events"])
            self.assertIn("race_finished", stages["race_finish"]["polled_events"])
            self.assertTrue(out_db.exists())
