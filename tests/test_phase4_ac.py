"""Phase 4 AC tests: ShmBuffer, AC decoder and end-to-end replay with synthetic blocks.

Values mirror a recorded AC 1.16.4 session (Indianapolis, practice, pit stop on lap 1); the
recording itself is not committed, so blocks are built from the ctypes structs here.
"""

from __future__ import annotations

import ctypes
import json
from pathlib import Path
import struct
import tempfile
import unittest

from racing.app.harness import LocalHarness
from racing.common.canonical import FlagType, Provenance, SessionType
from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingWriter, ReplayBuffer
from racing.sampler.buffers.shm import ShmBlockSpec, ShmBuffer
from racing.sampler.decoders.maps.ac import AC_SPEC, INT32_MAX
from racing.sampler.decoders.maps.ac_structs import AcGraphics, AcPhysics, AcStatic
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler

# ---------------------------------------------------------------------------- synthetic AC blocks


def _set_wstr(arr: ctypes.Array, text: str) -> None:
    for i, ch in enumerate(text[: len(arr) - 1]):
        arr[i] = ord(ch)


def ac_static(*, track: str = "aa_ims", car: str = "rss_gtm_macca_72_evo_v8") -> bytes:
    st = AcStatic()
    _set_wstr(st.smVersion, "1.7")
    _set_wstr(st.acVersion, "1.16.4")
    _set_wstr(st.track, track)
    _set_wstr(st.carModel, car)
    st.maxRpm = 7950
    st.maxFuel = 110.0
    st.trackSPlineLength = 4050.354
    return bytes(st)


def ac_graphics(
    *,
    packet_id: int,
    status: int = 2,
    session: int = 0,
    completed_laps: int = 0,
    position: int = 1,
    cur_ms: int = 14235,
    last_ms: int = 0,
    best_ms: int = 0,
    sector: int = 0,
    last_sector_ms: int = 0,
    distance: float = 3.0,
    norm_pos: float = 0.5,
    in_pit: int = 0,
    in_pit_lane: int = 0,
    flag: int = 0,
    session_time_left: float = -14850.0,
) -> bytes:
    g = AcGraphics()
    g.packetId = packet_id
    g.status = status
    g.session = session
    g.completedLaps = completed_laps
    g.position = position
    g.iCurrentTime = cur_ms
    g.iLastTime = last_ms
    g.iBestTime = best_ms
    g.currentSectorIndex = sector
    g.lastSectorTime = last_sector_ms
    g.distanceTraveled = distance
    g.normalizedCarPosition = norm_pos
    g.isInPit = in_pit
    g.isInPitLane = in_pit_lane
    g.flag = flag
    g.sessionTimeLeft = session_time_left
    _set_wstr(g.tyreCompound, "Dry (D)")
    return bytes(g)


def ac_physics(
    *,
    packet_id: int,
    fuel_l: float = 49.99,
    gear: int = 2,
    speed: float = 242.9,
    limiter: int = 0,
) -> bytes:
    p = AcPhysics()
    p.packetId = packet_id
    p.fuel = fuel_l
    p.gear = gear
    p.rpms = 7147
    p.speedKmh = speed
    p.pitLimiterOn = limiter
    p.brakeBias = 0.64
    p.airTemp = 29.4
    p.roadTemp = 36.2
    corners = [
        (24.6, 70.0, 58.0, 100.0, 52.0),
        (24.6, 70.0, 59.0, 99.99, 52.0),
        (23.5, 70.0, 61.0, 100.0, 46.0),
        (23.5, 71.0, 64.0, 100.0, 46.0),
    ]
    for i, (press, core, mid, wear, brake) in enumerate(corners):
        p.wheelsPressure[i] = press
        p.tyreCoreTemperature[i] = core
        p.tyreTempM[i] = mid
        p.tyreWear[i] = wear
        p.brakeTemp[i] = brake
    return bytes(p)


class _Decode:
    """Feeds synthetic channel payloads into a fresh decoder the way a buffer would."""

    def __init__(self, spec=AC_SPEC) -> None:
        self.decoder = spec.build_decoder()
        self.slots: dict[str, RawSlot] = {}
        self.seq = 0

    def __call__(self, ts: float, **channels: bytes):
        for ch, data in channels.items():
            self.seq += 1
            self.slots[ch] = RawSlot(ch, data, ts, self.seq)
        return self.decoder.decode(RawSnapshot(ts, dict(self.slots)))


class AcDecoderTests(unittest.TestCase):
    def test_canonical_values_units_and_provenance(self) -> None:
        dec = _Decode()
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
        dec = _Decode()
        dec(0.0, static=ac_static(), graphics=ac_graphics(packet_id=1, last_ms=INT32_MAX, best_ms=INT32_MAX))
        self.assertEqual(dec(0.1, physics=ac_physics(packet_id=1, gear=0)).own_car.gear, -1)
        f = dec(0.2, physics=ac_physics(packet_id=2, gear=1))
        self.assertEqual(f.own_car.gear, 0)
        self.assertIsNone(f.own_car.last_lap_time_ms)
        self.assertIsNone(f.own_car.best_lap_time_ms)

    def test_sector_times_from_last_sector_time_transitions(self) -> None:
        dec = _Decode()
        dec(0.0, static=ac_static(), graphics=ac_graphics(packet_id=1, sector=0))
        f = dec(34.15, graphics=ac_graphics(packet_id=2, sector=1, last_sector_ms=17174))
        self.assertEqual((f.own_car.sector, f.own_car.sector1_time_ms), (2, 17174))
        f = dec(53.75, graphics=ac_graphics(packet_id=3, sector=2, last_sector_ms=19603))
        self.assertEqual((f.own_car.sector1_time_ms, f.own_car.sector2_time_ms), (17174, 19603))
        f = dec(87.42, graphics=ac_graphics(packet_id=4, sector=0, completed_laps=1, last_ms=70442))
        self.assertEqual((f.own_car.current_lap, f.own_car.last_lap_time_ms), (2, 70442))
        self.assertIsNone(f.own_car.sector1_time_ms)

    def test_session_uid_stable_then_changes_on_restart_and_session_type(self) -> None:
        dec = _Decode()
        uid1 = dec(0.0, static=ac_static(), graphics=ac_graphics(packet_id=1, distance=10.0)).session.session_uid
        uid_same = dec(1.0, graphics=ac_graphics(packet_id=2, distance=900.0, completed_laps=1)).session.session_uid
        self.assertEqual(uid1, uid_same)
        uid_restart = dec(2.0, graphics=ac_graphics(packet_id=3, distance=5.0)).session.session_uid
        self.assertNotEqual(uid_restart, uid1)
        uid_race = dec(3.0, graphics=ac_graphics(packet_id=4, session=2, distance=6.0)).session.session_uid
        self.assertNotEqual(uid_race, uid_restart)

    def test_game_off_or_replay_ignores_garbage_blocks(self) -> None:
        dec = _Decode()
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
        dec = _Decode()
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


class _FakeBlock:
    def __init__(self, owner: "_FakeShm", name: str) -> None:
        self.owner = owner
        self.name = name
        self.size = len(owner.data[name])

    def read(self, size: int | None = None) -> bytes:
        hook = self.owner.on_read.get(self.name)
        if hook is not None:
            hook()
        data = self.owner.data[self.name]
        return data if size is None else data[:size]

    def close(self) -> None:
        pass


class _FakeShm:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.on_read: dict[str, object] = {}
        self.opened: list[str] = []

    def opener(self, name: str, min_size: int) -> _FakeBlock:
        if name not in self.data:
            raise FileNotFoundError(name)
        if len(self.data[name]) < min_size:
            raise ValueError(f"{name}: mapping too small")
        self.opened.append(name)
        return _FakeBlock(self, name)


def _counter_block(counter: int, size: int = 16) -> bytes:
    return struct.pack("<i", counter) + bytes(size - 4)


class ShmBufferTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shm = _FakeShm()
        self.mono = [0.0]
        self.buf = ShmBuffer(
            {"physics": ShmBlockSpec("phys", 16, 0), "static": ShmBlockSpec("stat", 8, None)},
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


def _write_ac_session(path: Path) -> None:
    """Two laps at Indianapolis with a pit-lane pass on lap 1, sampled every 0.5 s."""
    with RecordingWriter(path, game_id="ac", transport="shm") as w:
        seq = 0

        def put(ch: str, data: bytes, ts: float) -> None:
            nonlocal seq
            seq += 1
            w.write_slot(ch, data, ts, seq)

        put("static", ac_static(), 0.0)
        fuel = 49.99
        for i in range(400):
            ts = i * 0.5
            lap = 0 if ts < 87.0 else (1 if ts < 165.0 else 2)
            pit_lane = 1 if 69.5 <= ts < 108.0 else 0
            fuel -= 0.01
            put("physics", ac_physics(packet_id=i + 1, fuel_l=fuel, limiter=pit_lane), ts)
            put(
                "graphics",
                ac_graphics(
                    packet_id=i + 1,
                    completed_laps=lap,
                    last_ms={0: 0, 1: 70442, 2: 77594}[lap],
                    best_ms={0: 0, 1: 70442, 2: 70442}[lap],
                    sector=int(((ts % 80.0) / 80.0) * 3),
                    in_pit_lane=pit_lane,
                    distance=ts * 50.0,
                    norm_pos=(ts % 80.0) / 80.0,
                ),
                ts,
            )


def _write_ac_race(path: Path) -> None:
    """2-lap race, 20 cars: iLastTime updates a frame before completedLaps, the chequered flag
    arrives with the final lap change, then AC teleports the car to the pit box."""
    with RecordingWriter(path, game_id="ac", transport="shm") as w:
        seq = 0

        def put(ch: str, data: bytes, ts: float) -> None:
            nonlocal seq
            seq += 1
            w.write_slot(ch, data, ts, seq)

        def g(i: int, **kw) -> bytes:
            g_struct = AcGraphics.from_buffer_copy(ac_graphics(packet_id=i, session=2, **kw))
            g_struct.numberOfLaps = 2
            return bytes(g_struct)

        put("static", ac_static(), 0.0)
        frames = [
            (0.0, dict(completed_laps=0, position=19)),
            (40.0, dict(completed_laps=0, position=12, sector=1)),
            (79.51, dict(completed_laps=0, position=12, sector=2, last_ms=66155)),  # time first
            (79.53, dict(completed_laps=1, position=8, last_ms=66155)),
            (79.6, dict(completed_laps=1, position=8, last_ms=66155)),
            (110.0, dict(completed_laps=1, position=8, sector=2, last_ms=66155)),
            (132.99, dict(completed_laps=1, position=8, sector=2, last_ms=53472)),
            (133.00, dict(completed_laps=2, position=8, last_ms=53472, flag=5)),
            (133.05, dict(completed_laps=2, position=8, last_ms=53472, flag=5)),
            (133.10, dict(completed_laps=2, position=8, last_ms=53472, flag=5)),
            (137.97, dict(completed_laps=2, position=8, last_ms=53472, flag=5, in_pit=1, in_pit_lane=1)),
            (138.02, dict(completed_laps=2, position=8, last_ms=53472, flag=5, in_pit=1, in_pit_lane=1)),
        ]
        for i, (ts, kw) in enumerate(frames, start=1):
            put("physics", ac_physics(packet_id=i, fuel_l=40.0 - i * 0.1), ts)
            put("graphics", g(i, distance=ts * 60.0, **kw), ts)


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
