"""Every tool and the CLI on a finished five-lap race, and mid-race slices of it."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from racing.app.harness import LocalHarness
from racing.cli.harness import main as harness_cli
from racing.common.db import connect_db
from tests.support.fakes import FakeClock
from tests.support.five_lap_race import build_five_lap_race_db, derive_midrace_db


class FullRaceDatabaseTests(unittest.TestCase):
    def test_all_tools_and_cli_against_finished_five_lap_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "race_5laps.db"
            build_five_lap_race_db(db_path, wing_damage_fr_pct=17.0)

            conn = connect_db(db_path)
            try:
                clock = FakeClock(initial=620.0)
                with LocalHarness.from_db(conn, clock=clock, initial_cursor=0) as harness:
                    self.assertEqual(len(harness.list_tools("canonical")), 15)

                    caps_res = harness.call("get_capabilities")
                    self.assertTrue(caps_res.available)
                    assert caps_res.data is not None
                    self.assertEqual(caps_res.data["counts"]["native"], 82)
                    self.assertEqual(len(caps_res.data["available_tools"]), 15)
                    self.assertEqual(len(caps_res.data["supported_event_types"]), 22)
                    self.assertEqual(caps_res.data["telemetry"]["heartbeat_status"], "stopped")
                    self.assertTrue(caps_res.data["telemetry"]["telemetry_stale"])

                    summary = harness.call("get_race_summary")
                    self.assertTrue(summary.available)
                    self.assertAlmostEqual(summary.data_age or 0.0, 0.0, places=3)
                    assert summary.data is not None
                    self.assertEqual(summary.data["session"]["track"], "Sakhir")
                    self.assertEqual(summary.data["session"]["current_lap"], 5)
                    self.assertEqual(summary.data["session"]["total_laps"], 5)
                    self.assertEqual(summary.data["position_and_gaps"]["position"], 1)
                    self.assertIsNone(summary.data["position_and_gaps"]["car_ahead"])
                    self.assertEqual(summary.data["position_and_gaps"]["car_behind"]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(summary.data["strategy"]["wing_damage_fr_pct"], 17.0, places=1)

                    tyres = harness.call("get_tyre_status")
                    self.assertTrue(tyres.available)
                    self.assertAlmostEqual(tyres.data_age or 0.0, 0.0, places=3)
                    assert tyres.data is not None
                    self.assertEqual(tyres.data["compound"], "soft")
                    self.assertEqual(tyres.data["actual_compound"], "C3")
                    self.assertEqual(tyres.data["age_laps"], 5)
                    self.assertEqual(tyres.data["wear_summary"]["max_wear_corner"], "rl")
                    self.assertAlmostEqual(tyres.data["wear_summary"]["max_wear_pct"], 10.0, places=2)
                    self.assertAlmostEqual(tyres.data["wear_summary"]["wear_rate_pct_per_lap"], 1.985, places=2)
                    self.assertAlmostEqual(tyres.data["wear_summary"]["estimated_laps_to_cliff"], 32.7, places=1)

                    fuel = harness.call("get_fuel_status")
                    self.assertTrue(fuel.available)
                    assert fuel.data is not None
                    self.assertAlmostEqual(fuel.data["fuel_in_tank_kg"], 5.8, places=3)
                    self.assertAlmostEqual(fuel.data["burn_per_lap_kg"], 1.6, places=3)
                    self.assertEqual(fuel.data["burn_sample_laps"], 3)
                    self.assertEqual(fuel.data["race_laps_remaining"], 0.0)
                    self.assertFalse(fuel.data["pit_needed_for_fuel"])

                    lb = harness.call("get_leaderboard", {"top_n": 5, "around_player": 2})
                    self.assertTrue(lb.available)
                    assert lb.data is not None
                    self.assertEqual(lb.data["total_cars"], 20)
                    self.assertEqual(lb.data["entries"][0]["driver_name"], "HenryShao")
                    self.assertEqual(lb.data["entries"][1]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(lb.data["entries"][1]["gap_to_leader_s"], 19.5, places=3)

                    gap_ahead = harness.call("get_gap_to", {"target": "ahead"})
                    self.assertTrue(gap_ahead.available)
                    assert gap_ahead.data is not None
                    self.assertTrue(gap_ahead.data["is_leader"])
                    self.assertEqual(gap_ahead.data["gap_s"], 0.0)

                    gap_behind = harness.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_behind.available)
                    assert gap_behind.data is not None
                    self.assertEqual(gap_behind.data["target"]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(gap_behind.data["gap_s"], 19.5, places=3)

                    gap_p5 = harness.call("get_gap_to", {"target": "P5"})
                    self.assertTrue(gap_p5.available)
                    assert gap_p5.data is not None
                    self.assertEqual(gap_p5.data["target"]["driver_name"], "TheBearMan")

                    gap_name = harness.call("get_gap_to", {"target": "waffle"})
                    self.assertTrue(gap_name.available)
                    assert gap_name.data is not None
                    self.assertEqual(gap_name.data["target"]["position"], 6)
                    self.assertEqual(gap_name.data["target"]["driver_name"], "Waffle")

                    recent_all = harness.call("get_recent_events", {"n": 20})
                    self.assertTrue(recent_all.available)
                    self.assertAlmostEqual(recent_all.data_age or 0.0, 0.0, places=3)
                    assert recent_all.data is not None
                    self.assertEqual(recent_all.data["count"], 7)

                    recent_fb = harness.call("get_recent_events", {"n": 20, "types": ["flashback"]})
                    self.assertTrue(recent_fb.available)
                    assert recent_fb.data is not None
                    self.assertEqual(recent_fb.data["count"], 3)

                    recent_lap3 = harness.call("get_recent_events", {"n": 20, "since_lap": 3})
                    self.assertTrue(recent_lap3.available)
                    assert recent_lap3.data is not None
                    self.assertEqual(recent_lap3.data["count"], 3)

                    ev_types = harness.call("get_event_types")
                    self.assertTrue(ev_types.available)
                    assert ev_types.data is not None
                    self.assertEqual(ev_types.data["count"], 22)

                    sub_dmg = harness.call("subscribe", {"event_type": "car_damage"})
                    self.assertTrue(sub_dmg.available)
                    assert sub_dmg.data is not None
                    self.assertTrue(sub_dmg.data["currently_active"])
                    self.assertIn("17%", sub_dmg.data["active_state"])

                    unsub_wx = harness.call("unsubscribe", {"event_type": "weather_change"})
                    self.assertTrue(unsub_wx.available)
                    assert unsub_wx.data is not None
                    self.assertFalse(unsub_wx.data["subscribed"])

                    mute_y = harness.call("mute_for", {"event_type": "yellow_flag", "laps": 2})
                    self.assertTrue(mute_y.available)
                    assert mute_y.data is not None
                    self.assertEqual(mute_y.data["muted_until_lap"], 7)

                    unsub_mandatory = harness.call("unsubscribe", {"event_type": "race_finished"})
                    self.assertFalse(unsub_mandatory.available)

                    polled = harness.poll_events()
                    self.assertEqual([ev.type for ev in polled], ["race_finished"])
            finally:
                conn.close()

            # Verify car_damage active_state is False when wing damage is zero
            undamaged_db = Path(tmp) / "race_undamaged.db"
            build_five_lap_race_db(undamaged_db, wing_damage_fr_pct=0.0)
            conn_clean = connect_db(undamaged_db)
            try:
                with LocalHarness.from_db(conn_clean, clock=FakeClock(620.0)) as clean_harness:
                    sub_clean = clean_harness.call("subscribe", {"event_type": "car_damage"})
                    self.assertTrue(sub_clean.available)
                    assert sub_clean.data is not None
                    self.assertFalse(sub_clean.data["currently_active"])
            finally:
                conn_clean.close()

            cfg_path = Path(tmp) / "harness.yaml"
            cfg_path.write_text(
                f'db:\n  path: "{db_path.as_posix()}"\n',
                encoding="utf-8",
            )

            with mock.patch("racing.common.config.CONFIG_PATH", cfg_path):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli(["--as-of-latest", "--json", "call", "get_race_summary"])
                self.assertEqual(rc, 0)
                cli_summary = json.loads(stdout.getvalue())
                self.assertTrue(cli_summary["available"])
                self.assertAlmostEqual(cli_summary["data_age"], 0.0, places=3)

                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli(["--as-of-latest", "--json", "events"])
                self.assertEqual(rc, 0)
                cli_events = json.loads(stdout.getvalue())
                self.assertEqual([ev["type"] for ev in cli_events], ["race_finished"])

    def test_derived_midrace_slices_yellow_p16_lap2_p2_and_lap4_p1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_db = tmp_path / "src_5laps.db"
            build_five_lap_race_db(src_db)

            # Slice 1: Lap 1 yellow flag (sample_id=25, t=70.0s, P16)
            yellow_db = tmp_path / "slice_yellow.db"
            y_ts = derive_midrace_db(src_db, yellow_db, target_sample_id=25)
            conn_y = connect_db(yellow_db)
            try:
                with LocalHarness.from_db(conn_y, clock=FakeClock(y_ts + 0.05), initial_cursor=0) as h_y:
                    sub_y = h_y.call("subscribe", {"event_type": "yellow_flag"})
                    self.assertTrue(sub_y.available)
                    assert sub_y.data is not None
                    self.assertTrue(sub_y.data["currently_active"])
                    self.assertIn("yellow", (sub_y.data["active_state"] or "").lower())

                    gap_a = h_y.call("get_gap_to", {"target": "ahead"})
                    gap_b = h_y.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_a.available and gap_b.available)
                    assert gap_a.data is not None and gap_b.data is not None
                    self.assertEqual(gap_a.data["target"]["position"], 15)
                    self.assertEqual(gap_b.data["target"]["position"], 17)
                    self.assertAlmostEqual(gap_a.data["gap_s"], 0.8, places=2)
                    self.assertAlmostEqual(gap_b.data["gap_s"], 0.8, places=2)

                    self.assertEqual(
                        [ev.type for ev in h_y.poll_events()],
                        ["low_fuel", "flashback", "yellow_flag"],
                    )
            finally:
                conn_y.close()

            # Slice 2: Early Lap 2 (sample_id=69, t=158.0s, P2 chasing EJ Drifts, unexpired drs_state_changed)
            lap2_db = tmp_path / "slice_lap2.db"
            l2_ts = derive_midrace_db(src_db, lap2_db, target_sample_id=69)
            conn_l2 = connect_db(lap2_db)
            try:
                with LocalHarness.from_db(conn_l2, clock=FakeClock(l2_ts + 0.1), initial_cursor=0) as h_l2:
                    summary = h_l2.call("get_race_summary")
                    self.assertTrue(summary.available)
                    assert summary.data is not None
                    self.assertEqual(summary.data["session"]["current_lap"], 2)
                    self.assertEqual(summary.data["position_and_gaps"]["position"], 2)
                    self.assertFalse(summary.data["telemetry"]["telemetry_stale"])

                    gap_a = h_l2.call("get_gap_to", {"target": "ahead"})
                    gap_b = h_l2.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(gap_a.available and gap_b.available)
                    assert gap_a.data is not None and gap_b.data is not None
                    self.assertFalse(gap_a.data.get("is_leader", False))
                    self.assertEqual(gap_a.data["target"]["driver_name"], "EJ Drifts")
                    self.assertAlmostEqual(gap_a.data["gap_s"], 1.85, places=2)
                    self.assertEqual(gap_b.data["target"]["driver_name"], "Costadragon")
                    self.assertAlmostEqual(gap_b.data["gap_s"], 2.40, places=2)

                    self.assertEqual([ev.type for ev in h_l2.poll_events()], ["drs_state_changed"])
            finally:
                conn_l2.close()

            # Slice 3: Mid-Lap 4 (sample_id=210, t=440.0s, P1 live running metrics)
            lap4_db = tmp_path / "slice_lap4.db"
            l4_ts = derive_midrace_db(src_db, lap4_db, target_sample_id=210)
            conn_l4 = connect_db(lap4_db)
            try:
                with LocalHarness.from_db(conn_l4, clock=FakeClock(l4_ts + 0.05), initial_cursor=0) as h_l4:
                    fuel = h_l4.call("get_fuel_status")
                    self.assertTrue(fuel.available)
                    assert fuel.data is not None
                    self.assertAlmostEqual(fuel.data["burn_per_lap_kg"], 1.6, places=3)
                    self.assertEqual(fuel.data["burn_sample_laps"], 2)
                    self.assertGreater(fuel.data["race_laps_remaining"], 1.0)
                    self.assertFalse(fuel.data["pit_needed_for_fuel"])
                    self.assertFalse(fuel.data["telemetry"]["telemetry_stale"])

                    tyres = h_l4.call("get_tyre_status")
                    self.assertTrue(tyres.available)
                    assert tyres.data is not None
                    self.assertEqual(tyres.data["lap"], 4)
                    self.assertAlmostEqual(tyres.data["wear_summary"]["wear_rate_pct_per_lap"], 2.007, places=2)
                    self.assertGreater(tyres.data["wear_summary"]["estimated_laps_to_cliff"], 30.0)

                    for tool_def in h_l4.list_tools():
                        name = tool_def["name"]
                        args = {}
                        if name == "subscribe":
                            args = {"event_type": "yellow_flag"}
                        elif name == "unsubscribe":
                            args = {"event_type": "weather_change"}
                        elif name == "mute_for":
                            args = {"event_type": "yellow_flag", "laps": 1}
                        res = h_l4.call(name, args)
                        self.assertTrue(res.available, msg=f"{name} failed: {res.reason}")
            finally:
                conn_l4.close()
