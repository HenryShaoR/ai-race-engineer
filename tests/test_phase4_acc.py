"""Phase 4 ACC tests: ACC extends AC, ACC-specific semantics, end-to-end replay (synthetic blocks).

Values mirror a recorded ACC 1.7 race (Brands Hatch, McLaren 720S GT3 Evo, 20 cars): start under
red then green, pit stop on lap 1, local yellow in sector 2, blue flags, white and chequered.
"""

from __future__ import annotations

import ctypes
import json
from pathlib import Path
import tempfile
import unittest

from racing.app.harness import LocalHarness
from racing.common.canonical import CanonicalFrame, FlagsState, FlagType, OwnCarState, Provenance, SessionType
from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingWriter, ReplayBuffer
from racing.sampler.context import ContextTracker
from racing.sampler.decoders.maps.ac import AC_SPEC
from racing.sampler.decoders.maps.acc import ACC_REMOVED_FIELDS, ACC_SPEC
from racing.sampler.decoders.maps.ac_structs import AccGraphics, AccPhysics, AccStatic
from racing.sampler.registry import default_registry
from racing.sampler.rules.flags import FlagRule
from racing.sampler.sampler import Sampler


def _set_wstr(arr: ctypes.Array, text: str) -> None:
    for i, ch in enumerate(text[: len(arr) - 1]):
        arr[i] = ord(ch)


def acc_static() -> bytes:
    st = AccStatic()
    _set_wstr(st.smVersion, "1.9")
    _set_wstr(st.acVersion, "1.7")
    _set_wstr(st.track, "brands_hatch")
    _set_wstr(st.carModel, "mclaren_720s_gt3_evo")
    _set_wstr(st.trackConfiguration, "track config")
    st.numCars = 20
    st.maxRpm = 7700
    st.maxFuel = 120.0
    st.trackSPlineLength = 0.0  # ACC leaves this at 0
    _set_wstr(st.dryTyresName, "DHE")
    _set_wstr(st.wetTyresName, "WH")
    return bytes(st)


def acc_graphics(
    *,
    packet_id: int,
    status: int = 2,
    session: int = 2,
    session_index: int = 0,
    completed_laps: int = 0,
    position: int = 20,
    cur_ms: int = 11732,
    last_ms: int = 2147483647,
    best_ms: int = 2147483647,
    sector: int = 0,
    last_sector_ms: int = 0,
    distance: float = 310.0,
    in_pit_lane: int = 0,
    flag: int = 0,
    global_flags: dict[str, int] | None = None,
    rain: int = 0,
    grip: int = 2,
    tc: int = 6,
    abs_: int = 6,
    engine_map: int = 0,
    session_time_left: float = 300000.0,
) -> bytes:
    g = AccGraphics()
    g.packetId = packet_id
    g.status = status
    g.session = session
    g.sessionIndex = session_index
    g.completedLaps = completed_laps
    g.position = position
    g.iCurrentTime = cur_ms
    g.iLastTime = last_ms
    g.iBestTime = best_ms
    g.currentSectorIndex = sector
    g.lastSectorTime = last_sector_ms
    g.distanceTraveled = distance
    g.isInPitLane = in_pit_lane
    g.flag = flag
    g.isValidLap = 1  # stuck at 1 in ACC
    g.mandatoryPitDone = 1
    g.rainIntensity = rain
    g.trackGripStatus = grip
    g.TC = tc
    g.ABS = abs_
    g.EngineMap = engine_map
    g.sessionTimeLeft = session_time_left
    g.activeCars = 20
    for name, value in (global_flags or {"GlobalGreen": 1}).items():
        setattr(g, name, value)
    _set_wstr(g.tyreCompound, "dry_compound")
    _set_wstr(g.trackStatus, "OPTIMUM")
    return bytes(g)


def acc_physics(*, packet_id: int, fuel_l: float = 61.78, ready: bool = True, limiter: int = 0) -> bytes:
    p = AccPhysics()
    p.packetId = packet_id
    if not ready:
        return bytes(p)  # ACC's all-zero block before the car is loaded
    p.fuel = fuel_l
    p.gear = 2
    p.rpms = 4641
    p.speedKmh = 90.4
    p.pitLimiterOn = limiter
    p.brakeBias = 0.75  # per-car offset in ACC; not mapped
    p.airTemp = 30.1
    p.roadTemp = 37.3
    p.waterTemp = 78.0
    for i in range(4):
        p.wheelsPressure[i] = 24.6
        p.tyreCoreTemperature[i] = 70.0
        p.tyreTemp[i] = 70.0
        p.brakeTemp[i] = 157.0
        p.padLife[i] = 29.0
    return bytes(p)


class _Decode:
    def __init__(self, spec=ACC_SPEC) -> None:
        self.decoder = spec.build_decoder()
        self.slots: dict[str, RawSlot] = {}
        self.seq = 0

    def __call__(self, ts: float, **channels: bytes) -> CanonicalFrame:
        for ch, data in channels.items():
            self.seq += 1
            self.slots[ch] = RawSlot(ch, data, ts, self.seq)
        return self.decoder.decode(RawSnapshot(ts, dict(self.slots)))


class AccExtendsAcTests(unittest.TestCase):
    def test_acc_map_is_ac_map_minus_removed_plus_additions(self) -> None:
        ac_keys = set(AC_SPEC.build_field_map())
        acc_keys = set(ACC_SPEC.build_field_map())
        self.assertTrue(ACC_REMOVED_FIELDS <= ac_keys)
        self.assertEqual(ac_keys - ACC_REMOVED_FIELDS, ac_keys & acc_keys)
        self.assertTrue(
            {"own_car.tc_level", "own_car.engine_map", "tyres.fl.brake_pad_mm", "weather.track_grip"}
            <= acc_keys - ac_keys
        )

    def test_capabilities(self) -> None:
        caps = ACC_SPEC.build_decoder().capabilities()
        for field_path in (
            "standings.entries",
            "own_car.current_lap_invalid",
            "own_car.lap_distance_m",
            "session.track_length_m",
            "tyres.fl.wear_pct",
            "tyres.fl.surface_temp_c",
        ):
            self.assertEqual(caps[field_path], Provenance.UNAVAILABLE, field_path)
        for field_path in (
            "flags.sector_flags",
            "own_car.position",
            "own_car.brake_bias_pct",
            "tyres.fl.brake_pad_mm",
            "weather.rain_pct",
        ):
            self.assertEqual(caps[field_path], Provenance.NATIVE, field_path)


class AccDecoderTests(unittest.TestCase):
    def test_values_and_units(self) -> None:
        dec = _Decode()
        f = dec(30.0, static=acc_static(), physics=acc_physics(packet_id=12118), graphics=acc_graphics(packet_id=1))
        self.assertEqual(f.session.game_id, "acc")
        self.assertEqual(f.session.track_name, "brands_hatch")
        self.assertEqual(f.session.session_type, SessionType.RACE)
        self.assertEqual(f.session.session_time_left_s, 300.0)
        self.assertIsNone(f.session.track_length_m)
        car = f.own_car
        self.assertEqual((car.position, car.tc_level, car.abs_level, car.engine_map), (20, 6, 6, "map 1"))
        self.assertTrue(car.mandatory_pit_done)
        self.assertIsNone(car.lap_distance_m)
        self.assertEqual(car.brake_bias_pct, 58.0)  # raw 0.75 + verified 720S Evo offset (-17)
        self.assertIsNone(car.last_lap_time_ms)
        self.assertAlmostEqual(f.fuel.fuel_in_tank_kg, 61.78 * 0.75, places=2)
        self.assertEqual(f.fuel.fuel_capacity_kg, 90.0)
        self.assertEqual(f.tyres.compound, "dry")
        self.assertAlmostEqual(f.tyres.fl.inner_temp_c, 70.0)
        self.assertAlmostEqual(f.tyres.rr.brake_pad_mm, 29.0)
        self.assertIsNone(f.tyres.fl.wear_pct)
        self.assertEqual((f.weather.weather_condition, f.weather.rain_pct, f.weather.track_grip), ("dry", 0.0, "optimum"))
        wet = dec(31.0, graphics=acc_graphics(packet_id=2, rain=3, grip=4))
        self.assertEqual((wet.weather.weather_condition, wet.weather.track_grip), ("medium_rain", "damp"))

    def test_brake_bias_offsets_file_loads_and_is_editable(self) -> None:
        from racing.sampler.decoders.maps.acc import AccSpec, load_brake_bias_offsets

        bundled = load_brake_bias_offsets()
        self.assertEqual(bundled["mclaren_720s_gt3_evo"], -17.0)
        self.assertGreaterEqual(len(bundled), 40)
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "bias.yaml"
            custom.write_text(
                "offsets:\n  mclaren_720s_gt3_evo: -16.5\n  broken_car: fast\n", encoding="utf-8"
            )
            self.assertEqual(load_brake_bias_offsets(custom), {"mclaren_720s_gt3_evo": -16.5})
            dec = _Decode(AccSpec(brake_bias_file=custom))
            f = dec(1.0, static=acc_static(), physics=acc_physics(packet_id=1), graphics=acc_graphics(packet_id=1))
            self.assertEqual(f.own_car.brake_bias_pct, 58.5)
            self.assertEqual(load_brake_bias_offsets(Path(tmp) / "missing.yaml"), {})

    def test_brake_bias_unknown_car_is_not_guessed(self) -> None:
        st = AccStatic.from_buffer_copy(acc_static())
        for i in range(len(st.carModel)):
            st.carModel[i] = 0
        _set_wstr(st.carModel, "some_new_gt3")
        dec = _Decode()
        f = dec(1.0, static=bytes(st), physics=acc_physics(packet_id=1), graphics=acc_graphics(packet_id=1))
        self.assertIsNone(f.own_car.brake_bias_pct)

    def test_zero_physics_block_does_not_pin_fuel_at_zero(self) -> None:
        dec = _Decode()
        f = dec(0.15, static=acc_static(), graphics=acc_graphics(packet_id=1), physics=acc_physics(packet_id=126, ready=False))
        self.assertIsNone(f.fuel.fuel_in_tank_kg)  # capacity (static) is known, level is not
        self.assertIsNone(f.own_car.speed_kph)
        f = dec(3.87, physics=acc_physics(packet_id=200, fuel_l=62.0))
        self.assertAlmostEqual(f.fuel.fuel_in_tank_kg, 46.5)
        f = dec(416.0, physics=acc_physics(packet_id=300, ready=False))  # shutting down
        self.assertAlmostEqual(f.fuel.fuel_in_tank_kg, 46.5)

    def test_flags_priority_and_sector_yellows(self) -> None:
        dec = _Decode()
        dec(0.0, static=acc_static(), graphics=acc_graphics(packet_id=1))
        cases = [
            ({"GlobalGreen": 1}, 7, FlagType.GREEN),
            ({"GlobalYellow": 1, "GlobalYellow2": 1}, 0, FlagType.YELLOW),  # own flag never yellow
            ({"GlobalYellow": 1, "GlobalYellow2": 1}, 1, FlagType.YELLOW),  # yellow outranks blue
            ({"GlobalGreen": 1}, 1, FlagType.BLUE),
            ({"GlobalWhite": 1}, 1, FlagType.BLUE),
            ({"GlobalWhite": 1}, 0, FlagType.WHITE),
            ({"GlobalChequered": 1}, 0, FlagType.CHEQUERED),
            ({"GlobalGreen": 1}, 8, FlagType.ORANGE),
            ({"GlobalGreen": 1}, 3, FlagType.BLACK),
        ]
        for i, (globals_, own, expected) in enumerate(cases):
            f = dec(1.0 + i, graphics=acc_graphics(packet_id=10 + i, flag=own, global_flags=globals_))
            self.assertEqual(f.flags.flag, expected, (globals_, own))
        red = dec(40.0, graphics=acc_graphics(packet_id=98, completed_laps=2, global_flags={"GlobalRed": 1}))
        self.assertEqual(red.flags.flag, FlagType.RED)  # mid-race red is a real red flag
        f = dec(50.0, graphics=acc_graphics(packet_id=99, global_flags={"GlobalYellow": 1, "GlobalYellow2": 1}))
        self.assertEqual(f.flags.sector_flags, (FlagType.NONE, FlagType.YELLOW, FlagType.NONE))
        f = dec(51.0, graphics=acc_graphics(packet_id=100, global_flags={"GlobalGreen": 1}))
        self.assertEqual(f.flags.sector_flags, (FlagType.GREEN, FlagType.GREEN, FlagType.GREEN))

    def test_sector_split_is_cumulative_in_acc(self) -> None:
        dec = _Decode()
        dec(194.0, static=acc_static(), graphics=acc_graphics(packet_id=1, completed_laps=1, sector=0))
        f = dec(225.92, graphics=acc_graphics(packet_id=2, completed_laps=1, sector=1, last_sector_ms=32060))
        self.assertEqual(f.own_car.sector1_time_ms, 32060)
        f = dec(282.60, graphics=acc_graphics(packet_id=3, completed_laps=1, sector=2, last_sector_ms=88732))
        self.assertEqual(f.own_car.sector2_time_ms, 56672)

    def test_lap_wrap_before_lap_counter_is_held(self) -> None:
        dec = _Decode()
        dec(375.0, static=acc_static(), graphics=acc_graphics(packet_id=1, completed_laps=2, sector=2, last_ms=126442))
        # sector + timer reset arrive one frame before completedLaps / iLastTime
        early = dec(412.50, graphics=acc_graphics(packet_id=2, completed_laps=2, sector=0, cur_ms=10, last_ms=126442))
        self.assertEqual((early.own_car.current_lap, early.own_car.sector), (3, 3))
        done = dec(412.53, graphics=acc_graphics(packet_id=3, completed_laps=3, sector=0, cur_ms=40, last_ms=92202))
        self.assertEqual((done.own_car.current_lap, done.own_car.last_lap_time_ms), (4, 92202))
        # a wrap with no lap increment (e.g. back to pits) is accepted after the hold window
        dec(500.0, graphics=acc_graphics(packet_id=4, completed_laps=3, sector=2))
        dec(500.1, graphics=acc_graphics(packet_id=5, completed_laps=3, sector=0))
        late = dec(501.2, graphics=acc_graphics(packet_id=6, completed_laps=3, sector=0))
        self.assertEqual(late.own_car.sector, 1)

    def test_start_procedure_red_is_formation_not_red_flag(self) -> None:
        from racing.common.canonical import SafetyCarStatus

        dec = _Decode()
        grid = dec(0.15, static=acc_static(), graphics=acc_graphics(packet_id=1, global_flags={"GlobalRed": 1}))
        self.assertEqual(grid.flags.flag, FlagType.NONE)
        self.assertEqual(grid.flags.safety_car, SafetyCarStatus.FORMATION)
        go = dec(43.53, graphics=acc_graphics(packet_id=2, flag=7, global_flags={"GlobalGreen": 1}))
        self.assertEqual((go.flags.flag, go.flags.safety_car), (FlagType.GREEN, SafetyCarStatus.NONE))
        practice = dec(50.0, graphics=acc_graphics(packet_id=3, session=0, global_flags={"GlobalRed": 1}))
        self.assertEqual(practice.flags.flag, FlagType.RED)

    def test_own_white_is_slow_car_not_last_lap(self) -> None:
        dec = _Decode()
        dec(0.0, static=acc_static(), graphics=acc_graphics(packet_id=1))
        f = dec(70.68, graphics=acc_graphics(packet_id=2, flag=4, global_flags={"GlobalGreen": 1}))
        self.assertEqual(f.flags.flag, FlagType.GREEN)
        f = dec(343.5, graphics=acc_graphics(packet_id=3, flag=0, global_flags={"GlobalWhite": 1}))
        self.assertEqual(f.flags.flag, FlagType.WHITE)

    def test_penalty_becomes_pena_native_event_once(self) -> None:
        from racing.app.agent.voice.events import format_proactive_event_prompt
        from racing.common.canonical import EventRecord

        dec = _Decode()
        dec(0.0, static=acc_static(), graphics=acc_graphics(packet_id=1))
        g = AccGraphics.from_buffer_copy(acc_graphics(packet_id=2, completed_laps=1))
        g.penalty = 11  # observed: DSQ for pit-lane speeding with penalties enabled
        f = dec(163.1, graphics=bytes(g))
        self.assertEqual(len(f.native_events), 1)
        ev = f.native_events[0]
        self.assertEqual(ev.code, "PENA")
        self.assertEqual(
            {k: ev.payload[k] for k in ("penalty", "infringement", "category", "is_player", "lap")},
            {
                "penalty": "disqualified",
                "infringement": "pit_lane_speeding",
                "category": "disqualification",
                "is_player": True,
                "lap": 2,
            },
        )
        self.assertEqual(ev.payload["summary"], "Disqualified for pit lane speeding")
        g.packetId = 3
        self.assertEqual(dec(164.0, graphics=bytes(g)).native_events, [])  # still active: no repeat

        g.packetId, g.penalty = 4, 8
        stop_go = dec(165.0, graphics=bytes(g)).native_events[0].payload
        self.assertEqual((stop_go["penalty"], stop_go["stop_go_seconds"]), ("stop_go", 10))
        self.assertNotIn("penalty_seconds", stop_go)
        record = EventRecord(
            id=None, session_id=1, type="penalty_issued", priority=2, lap=2, created_at=165.0,
            valid_until=None, dedupe_key=None, payload=stop_go,
        )
        prompt = format_proactive_event_prompt(record, harness=None)  # type: ignore[arg-type]
        self.assertIn("10 second stop-and-go", prompt)
        self.assertNotIn("NO time penalty", prompt)

    def test_drive_through_clearing_is_served_but_dsq_never_is(self) -> None:
        dec = _Decode()
        dec(0.0, static=acc_static(), graphics=acc_graphics(packet_id=1))
        g = AccGraphics.from_buffer_copy(acc_graphics(packet_id=2))
        g.penalty = 7  # drive-through for pit speeding
        self.assertEqual(dec(10.0, graphics=bytes(g)).native_events[0].code, "PENA")
        g.packetId, g.penalty = 3, 0
        served = dec(80.0, graphics=bytes(g)).native_events
        self.assertEqual([e.code for e in served], ["DTSV"])
        g.packetId, g.penalty = 4, 11  # DSQ
        dec(90.0, graphics=bytes(g))
        g.packetId, g.penalty = 5, 0
        self.assertEqual(dec(95.0, graphics=bytes(g)).native_events, [])

    def test_session_index_changes_uid(self) -> None:
        dec = _Decode()
        race1 = dec(0.0, static=acc_static(), graphics=acc_graphics(packet_id=1, session_index=0)).session.session_uid
        race2 = dec(1.0, graphics=acc_graphics(packet_id=2, session_index=1)).session.session_uid
        self.assertNotEqual(race1, race2)

    def test_off_status_ignores_garbage(self) -> None:
        dec = _Decode()
        dec(0.0, static=acc_static(), physics=acc_physics(packet_id=1), graphics=acc_graphics(packet_id=1, completed_laps=3))
        f = dec(416.35, graphics=acc_graphics(packet_id=0, status=0, completed_laps=0, position=0))
        self.assertEqual((f.own_car.current_lap, f.own_car.position), (4, 20))


class OncePerLapFlagTests(unittest.TestCase):
    def test_white_interrupted_by_blue_announces_last_lap_once(self) -> None:
        rule = FlagRule(debounce_samples=1)
        tracker = ContextTracker()
        got: list[str] = []
        for i, flag in enumerate([FlagType.WHITE, FlagType.BLUE, FlagType.WHITE, FlagType.BLUE, FlagType.WHITE]):
            frame = CanonicalFrame(timestamp_s=float(i), own_car=OwnCarState(current_lap=3), flags=FlagsState(flag=flag))
            got += [e.event_type for e in rule.evaluate(frame, tracker.update(frame))]
        self.assertEqual(got, ["last_lap", "blue_flag"])


def _write_acc_race(path: Path) -> None:
    """Start under red, green at 43.5 s, pit lane on lap 1, yellow in sector 2, white, chequered."""
    with RecordingWriter(path, game_id="acc", transport="shm") as w:
        seq = 0

        def put(ch: str, data: bytes, ts: float) -> None:
            nonlocal seq
            seq += 1
            w.write_slot(ch, data, ts, seq)

        put("static", acc_static(), 0.0)
        put("physics", acc_physics(packet_id=126, ready=False), 0.0)
        laps = [(0.0, 193.87, 145592), (193.87, 320.32, 126442), (320.32, 412.53, 92202)]
        fuel = 62.0
        for i in range(1, 830):
            ts = i * 0.5
            lap_idx = next((n for n, (a, b, _) in enumerate(laps) if a <= ts < b), 3)
            start = laps[min(lap_idx, 2)][0]
            frac = min(0.999, (ts - start) / ((laps[lap_idx][1] - start) if lap_idx < 3 else 100.0))
            sector = 0 if lap_idx == 3 else min(2, int(frac * 3))
            last = laps[lap_idx - 1][2] if lap_idx > 0 else 2147483647
            if ts < 43.5:
                g_flags, own = {"GlobalRed": 1}, 0
            elif lap_idx == 1 and 243.8 <= ts < 252.6:
                g_flags, own = {"GlobalYellow": 1, "GlobalYellow2": 1}, 0
            elif lap_idx == 2 and ts >= 398.0 or lap_idx == 3:
                g_flags, own = {"GlobalChequered": 1}, 0
            elif lap_idx == 2 and ts >= 343.5:
                g_flags, own = {"GlobalWhite": 1}, 0
            else:
                g_flags, own = {"GlobalGreen": 1}, 1 if lap_idx >= 1 and 268.0 <= ts < 276.0 else 0
            pit = 1 if 138.9 <= ts < 194.9 else 0
            fuel -= 0.012
            put("physics", acc_physics(packet_id=1000 + i, fuel_l=fuel, limiter=pit), ts)
            put(
                "graphics",
                acc_graphics(
                    packet_id=i,
                    completed_laps=lap_idx,
                    last_ms=last,
                    best_ms=92202 if lap_idx == 3 else 2147483647,
                    sector=sector,
                    cur_ms=int((ts - start) * 1000),
                    in_pit_lane=pit,
                    distance=ts * 40.0,
                    flag=own,
                    global_flags=g_flags,
                    position=13 if 106.0 <= ts < 145.0 else 20,
                ),
                ts,
            )


class AccEndToEndTests(unittest.TestCase):
    def test_acc_race_replay_events_laps_and_tools(self) -> None:
        self.assertEqual(default_registry().get("acc").transport, "shm")
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "acc.rec"
            _write_acc_race(rec)
            conn = connect_db(Path(tmp) / "t.db")
            apply_migrations(conn)
            try:
                buf = ReplayBuffer(rec, speed=0.0)
                Sampler(
                    buffer=buf,
                    decoder=default_registry().get("acc").build_decoder(),
                    conn=conn,
                    clock=lambda: buf.last_timestamp_s,
                ).run_replay()
                end = buf.last_timestamp_s

                laps = conn.execute("SELECT lap_number, lap_time_ms FROM laps ORDER BY lap_number").fetchall()
                self.assertEqual([tuple(r) for r in laps], [(1, 145592), (2, 126442), (3, 92202)])
                events = [(r[0], json.loads(r[1])) for r in conn.execute("SELECT type, payload FROM events ORDER BY id")]
                types = [t for t, _ in events]
                self.assertNotIn("red_flag", types)  # grid / formation red lights are not a red flag
                race_start = next(p for t, p in events if t == "green_flag")
                self.assertTrue(race_start.get("race_start"))
                for expected in ("yellow_flag", "green_flag", "blue_flag", "last_lap",
                                 "race_finished", "pit_entry", "pit_exit", "position_changed"):
                    self.assertIn(expected, types)
                self.assertEqual(types.count("lap_completed"), 3)
                self.assertEqual(types.count("last_lap"), 1)
                yellow = next(p for t, p in events if t == "yellow_flag")
                self.assertEqual(yellow["sectors"], [2])

                with LocalHarness.from_db(conn, clock=lambda: end, stale_threshold_s=1e9) as h:
                    self.assertFalse(h.call("get_leaderboard", {}).available)
                    tyres = h.call("get_tyre_status", {}).data
                    self.assertFalse(tyres["wear_summary"]["available"])
                    self.assertEqual(tyres["corners"]["fl"]["brake_pad_mm"], 29.0)
                    summary = h.call("get_race_summary", {}).data
                    self.assertEqual(summary["car_settings"]["engine_map"], "map 1")
                    self.assertEqual(summary["conditions"]["track_grip"], "optimum")
                    ev_types = {e["event_type"]: e for e in h.call("get_event_types", {}).data["event_types"]}
                    self.assertFalse(ev_types["tyre_wear_warning"]["supported"])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
