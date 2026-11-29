"""Phase 4 AC tests: ShmBuffer, AC decoder and end-to-end replay with synthetic blocks.

Values mirror a recorded AC 1.16.4 session (Indianapolis, practice, pit stop on lap 1); the
recording itself is not committed, so blocks are built from the ctypes structs here.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.common.canonical import FlagType, Provenance, SessionType
from racing.common.db import apply_migrations, connect_db
from racing.common.units import INT32_MAX
from racing.sampler.buffers.replay import ReplayBuffer
from racing.sampler.buffers.shm import ShmBlockSpec, ShmBuffer
from racing.sampler.buffers.shm_consistency import Counter
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler
from tests.support.ac import (
    _counter_block,
    _write_ac_race,
    _write_ac_session,
    ac_graphics,
    ac_physics,
    ac_static,
    decode_ac,
)
from tests.support.fakes import FakeShm

# ---------------------------------------------------------------------------- synthetic AC blocks












class AcDecoderTests(unittest.TestCase):
    def test_canonical_values_units_and_provenance(self) -> None:
        dec = decode_ac()
        f = dec(0.0, static=ac_static(), physics=ac_physics(packet_id=4445), graphics=ac_graphics(packet_id=1))
        self.assertEqual(f.session.game_id, "ac")
        self.assertEqual(f.session.track_name, "aa_ims")
        self.assertEqual(f.session.session_type, SessionType.PRACTICE)
        self.assertIsNone(f.session.session_time_left_s)  # negative in open practice
        self.assertAlmostEqual(f.session.track_length_m, 4050.354, places=2)
        self.assertTrue(f.session.session_uid)
        car = f.own_car
        self.assertEqual((car.current_lap, car.position, car.sector, car.gear), (1, 1, 1, 1))
        self.assertIsNone(car.last_lap_time_ms)
        self.assertAlmostEqual(car.lap_distance_m, 2025.2, places=1)
        self.assertEqual(car.brake_bias_pct, 64.0)
        self.assertAlmostEqual(f.fuel.fuel_in_tank_kg, 49.99 * 0.75, places=2)
        self.assertAlmostEqual(f.fuel.fuel_capacity_kg, 82.5)
        self.assertEqual(f.tyres.compound, "Dry (D)")
        self.assertAlmostEqual(f.tyres.fl.surface_temp_c, 58.0, places=3)
        self.assertAlmostEqual(f.tyres.fl.inner_temp_c, 70.0, places=3)
        self.assertAlmostEqual(f.tyres.fr.wear_pct, 0.01, places=2)  # 100 - 99.99
        self.assertAlmostEqual(f.tyres.rr.brake_temp_c, 46.0, places=3)
        self.assertAlmostEqual(f.weather.track_temp_c, 36.2, places=3)

        caps = dec.decoder.capabilities()
        for unavailable in (
            "standings.entries",
            "own_car.current_lap_invalid",
            "own_car.tc_level",
            "own_car.engine_map",
            "tyres.fl.brake_pad_mm",
            "flags.sector_flags",
            "flags.safety_car",
        ):
            self.assertEqual(caps[unavailable], Provenance.UNAVAILABLE, unavailable)
        for native in ("session.session_uid", "own_car.lap_distance_m", "own_car.sector1_time_ms", "flags.flag"):
            self.assertEqual(caps[native], Provenance.NATIVE, native)

    def test_reverse_neutral_gear_and_lap_time_sentinels(self) -> None:
        dec = decode_ac()
        dec(0.0, static=ac_static(), graphics=ac_graphics(packet_id=1, last_ms=INT32_MAX, best_ms=INT32_MAX))
        self.assertEqual(dec(0.1, physics=ac_physics(packet_id=1, gear=0)).own_car.gear, -1)
        f = dec(0.2, physics=ac_physics(packet_id=2, gear=1))
        self.assertEqual(f.own_car.gear, 0)
        self.assertIsNone(f.own_car.last_lap_time_ms)
        self.assertIsNone(f.own_car.best_lap_time_ms)

    def test_sector_times_from_last_sector_time_transitions(self) -> None:
        dec = decode_ac()
        dec(0.0, static=ac_static(), graphics=ac_graphics(packet_id=1, sector=0))
        f = dec(34.15, graphics=ac_graphics(packet_id=2, sector=1, last_sector_ms=17174))
        self.assertEqual((f.own_car.sector, f.own_car.sector1_time_ms), (2, 17174))
        f = dec(53.75, graphics=ac_graphics(packet_id=3, sector=2, last_sector_ms=19603))
        self.assertEqual((f.own_car.sector1_time_ms, f.own_car.sector2_time_ms), (17174, 19603))
        f = dec(87.42, graphics=ac_graphics(packet_id=4, sector=0, completed_laps=1, last_ms=70442))
        self.assertEqual((f.own_car.current_lap, f.own_car.last_lap_time_ms), (2, 70442))
        self.assertIsNone(f.own_car.sector1_time_ms)

    def test_a_track_with_many_sectors_is_grouped_into_three(self) -> None:
        dec = decode_ac()
        dec(0.0, static=ac_static(track="ks_nordschleife", sector_count=9), graphics=ac_graphics(packet_id=1, sector=0))
        seen = []
        for idx in range(1, 9):  # each of the nine AC sectors takes 10 s
            f = dec(10.0 * idx, graphics=ac_graphics(packet_id=idx + 1, sector=idx, last_sector_ms=10000))
            seen.append(f.own_car.sector)
        self.assertEqual(seen, [1, 1, 2, 2, 2, 3, 3, 3])
        self.assertEqual((f.own_car.sector1_time_ms, f.own_car.sector2_time_ms), (30000, 30000))

    def test_joining_mid_lap_leaves_sector_times_unknown_until_the_line(self) -> None:
        dec = decode_ac()
        dec(0.0, static=ac_static(sector_count=9), graphics=ac_graphics(packet_id=1, sector=4))
        f = dec(10.0, graphics=ac_graphics(packet_id=2, sector=6, last_sector_ms=10000))
        self.assertEqual((f.own_car.sector, f.own_car.sector1_time_ms, f.own_car.sector2_time_ms), (3, None, None))

    def test_session_uid_stable_then_changes_on_restart_and_session_type(self) -> None:
        dec = decode_ac()
        uid1 = dec(0.0, static=ac_static(), graphics=ac_graphics(packet_id=1, distance=10.0)).session.session_uid
        uid_same = dec(1.0, graphics=ac_graphics(packet_id=2, distance=900.0, completed_laps=1)).session.session_uid
        self.assertEqual(uid1, uid_same)
        uid_restart = dec(2.0, graphics=ac_graphics(packet_id=3, distance=5.0)).session.session_uid
        self.assertNotEqual(uid_restart, uid1)
        uid_race = dec(3.0, graphics=ac_graphics(packet_id=4, session=2, distance=6.0)).session.session_uid
        self.assertNotEqual(uid_race, uid_restart)

    def test_game_off_or_replay_ignores_garbage_blocks(self) -> None:
        dec = decode_ac()
        dec(
            0.0,
            static=ac_static(),
            physics=ac_physics(packet_id=1),
            graphics=ac_graphics(packet_id=1, completed_laps=2),
        )
        garbage = ac_graphics(packet_id=0, status=0, completed_laps=0, position=0)
        f = dec(5.0, graphics=garbage, physics=ac_physics(packet_id=2, fuel_l=0.0, speed=0.0))
        self.assertEqual((f.own_car.current_lap, f.own_car.position), (3, 1))
        self.assertAlmostEqual(f.fuel.fuel_in_tank_kg, 49.99 * 0.75, places=2)
        replay = dec(6.0, graphics=ac_graphics(packet_id=5, status=1, completed_laps=7))
        self.assertEqual(replay.own_car.current_lap, 3)

    def test_flag_codes(self) -> None:
        dec = decode_ac()
        dec(0.0, static=ac_static(), graphics=ac_graphics(packet_id=1))
        expected = {
            1: FlagType.BLUE,
            2: FlagType.YELLOW,
            3: FlagType.BLACK,
            4: FlagType.NONE,  # ignored: meaning depends on the Content Manager setting
            5: FlagType.CHEQUERED,
            6: FlagType.PENALTY,
            0: FlagType.NONE,
        }
        for i, (code, flag) in enumerate(expected.items()):
            f = dec(1.0 + i, graphics=ac_graphics(packet_id=10 + i, flag=code))
            self.assertEqual(f.flags.flag, flag)


class GameRulesTests(unittest.TestCase):
    def test_rules_prompts_and_fallbacks(self) -> None:
        from racing.common.games import get_game_prompt, is_refueling_allowed, rules_for

        self.assertFalse(is_refueling_allowed("f1_26"))
        self.assertFalse(is_refueling_allowed("f1_24"))  # unknown F1 year falls back to 'f1'
        self.assertTrue(is_refueling_allowed("ac"))
        self.assertTrue(is_refueling_allowed("acc"))
        self.assertTrue(is_refueling_allowed(None))
        self.assertEqual(rules_for("ac").tyre_wear_cliff_pct, 5.0)
        self.assertEqual(rules_for("f1_25").tyre_wear_cliff_pct, 75.0)
        self.assertEqual(rules_for("iracing").tyre_wear_cliff_pct, 75.0)  # unsupported game: defaults
        self.assertIn("Assetto Corsa Competizione", get_game_prompt("acc") or "")
        self.assertIn("AiRaceEngineer in-game app", get_game_prompt("ac") or "")
        self.assertIsNone(get_game_prompt("iracing"))


# ---------------------------------------------------------------------------- ShmBuffer








class ShmBufferTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shm = FakeShm()
        self.mono = [0.0]
        self.buf = ShmBuffer(
            {"physics": ShmBlockSpec("phys", 16, Counter()), "static": ShmBlockSpec("stat", 8)},
            opener=self.shm.opener,
            clock=lambda: 100.0 + self.mono[0],
            monotonic=lambda: self.mono[0],
            stall_s=2.0,
            reopen_interval_s=1.0,
        )

    def test_missing_mapping_is_game_not_running_and_retried(self) -> None:
        self.buf.open()
        self.assertEqual(self.buf.snapshot().slots, {})
        self.shm.data["phys"] = _counter_block(1)
        self.assertEqual(self.buf.snapshot().slots, {})  # retry throttled
        self.mono[0] = 1.5
        self.assertIn("physics", self.buf.snapshot().slots)

    def test_mapping_smaller_than_struct_is_rejected(self) -> None:
        self.shm.data["phys"] = _counter_block(1, size=8)
        self.buf.open()
        self.assertEqual(self.buf.snapshot().slots, {})
        self.assertEqual(self.shm.opened, [])

    def test_unchanged_counter_keeps_seq_and_static_compared_by_content(self) -> None:
        self.shm.data.update(phys=_counter_block(1), stat=b"static!!")
        self.buf.open()
        s1 = self.buf.snapshot()
        s2 = self.buf.snapshot()
        self.assertEqual(s1.slots["physics"].seq, s2.slots["physics"].seq)
        self.assertEqual(s1.slots["static"].seq, s2.slots["static"].seq)
        self.shm.data["phys"] = _counter_block(2)
        s3 = self.buf.snapshot()
        self.assertGreater(s3.slots["physics"].seq, s2.slots["physics"].seq)

    def test_torn_read_retried_then_rejected(self) -> None:
        self.shm.data.update(phys=_counter_block(1), stat=b"static!!")
        self.buf.open()
        first = self.buf.snapshot().slots["physics"]
        counter = [10]

        def bump() -> None:  # the game writes between our copy and the counter re-check
            counter[0] += 1
            self.shm.data["phys"] = _counter_block(counter[0])

        self.shm.on_read["phys"] = bump
        snap = self.buf.snapshot()
        self.assertEqual(snap.slots["physics"], first)  # previous slot kept
        self.assertEqual(self.buf.torn_reads, self.buf.max_read_retries)

        calls = [0]

        def bump_once() -> None:
            if calls[0] == 0:
                bump()
            calls[0] += 1

        self.shm.on_read["phys"] = bump_once
        snap = self.buf.snapshot()
        self.assertNotEqual(snap.slots["physics"].seq, first.seq)

    def test_stalled_counter_reopens_block(self) -> None:
        self.shm.data.update(phys=_counter_block(1), stat=b"static!!")
        self.buf.open()
        self.buf.snapshot()
        self.mono[0] = 2.5
        self.buf.snapshot()  # stall detected -> closed
        self.assertNotIn("physics", self.buf.connected_channels)
        self.mono[0] = 4.0
        self.buf.snapshot()
        self.assertEqual(self.shm.opened.count("phys"), 2)


# ---------------------------------------------------------------------------- end to end






class AcEndToEndTests(unittest.TestCase):
    def test_ac_race_finish_announced_and_post_race_pit_teleport_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "ac_race.rec"
            _write_ac_race(rec)
            conn = connect_db(Path(tmp) / "t.db")
            apply_migrations(conn)
            try:
                buf = ReplayBuffer(rec, speed=0.0)
                Sampler(
                    buffer=buf,
                    decoder=default_registry().get("ac").build_decoder(),
                    conn=conn,
                    clock=lambda: buf.last_timestamp_s,
                ).run_replay()
                events = [(r[0], json.loads(r[1])) for r in conn.execute("SELECT type, payload FROM events ORDER BY id")]
                types = [t for t, _ in events]
                self.assertEqual(types.count("race_finished"), 1)
                self.assertTrue(next(p for t, p in events if t == "race_finished")["player_finished"])
                self.assertNotIn("pit_entry", types)
                laps = conn.execute("SELECT lap_number, lap_time_ms FROM laps ORDER BY lap_number").fetchall()
                self.assertEqual([tuple(r) for r in laps], [(1, 66155), (2, 53472)])
            finally:
                conn.close()

    def test_ac_replay_through_sampler_and_tools_degrade(self) -> None:
        self.assertEqual(default_registry().get("ac").transport, "shm")
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "ac.rec"
            _write_ac_session(rec)
            conn = connect_db(Path(tmp) / "t.db")
            apply_migrations(conn)
            try:
                buf = ReplayBuffer(rec, speed=0.0)
                sampler = Sampler(
                    buffer=buf,
                    decoder=default_registry().get("ac").build_decoder(),
                    conn=conn,
                    clock=lambda: buf.last_timestamp_s,
                )
                sampler.run_replay()
                end = buf.last_timestamp_s

                sessions = conn.execute("SELECT game_id, track, session_type FROM sessions").fetchall()
                self.assertEqual([tuple(r) for r in sessions], [("ac", "aa_ims", "practice")])
                laps = conn.execute("SELECT lap_number, lap_time_ms FROM laps ORDER BY lap_number").fetchall()
                self.assertEqual([tuple(r) for r in laps], [(1, 70442), (2, 77594)])
                events = conn.execute("SELECT type, payload FROM events ORDER BY id").fetchall()
                types = [r[0] for r in events]
                self.assertIn("pit_entry", types)
                self.assertIn("pit_exit", types)
                lap_events = [json.loads(r[1]) for r in events if r[0] == "lap_completed"]
                self.assertEqual(len(lap_events), 2)
                self.assertTrue(all(e["is_valid"] is None for e in lap_events))  # AC cannot tell

                with LocalHarness.from_db(conn, clock=lambda: end, stale_threshold_s=1e9) as h:
                    self.assertFalse(h.call("get_leaderboard", {}).available)
                    fuel_res = h.call("get_fuel_status", {})
                    self.assertTrue(fuel_res.available)
                    self.assertGreater(fuel_res.data["fuel_in_tank_kg"], 0.0)
                    self.assertIsNone(h.call("get_lap_times", {}).data["valid_laps"])
                    wear = h.call("get_tyre_status", {}).data["wear_summary"]
                    self.assertEqual(wear["wear_cliff_pct"], 5.0)  # AC-specific cliff
                    ev_types = {
                        e["event_type"]: e for e in h.call("get_event_types", {}).data["event_types"]
                    }
                    self.assertFalse(ev_types["safety_car"]["supported"])
                    self.assertTrue(ev_types["yellow_flag"]["supported"])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
