"""AC + AiRaceEngineer in-game app: layout parity, the app itself (stubbed AC API), seqlock,
standings decoding, recorder/probe/installer and an end-to-end replay. All synthetic."""

from __future__ import annotations

import ast
import ctypes
import importlib.util
import json
import mmap
from pathlib import Path
import struct
import sys
import tempfile
import types
import unittest

from racing.app.harness import LocalHarness
from racing.common.canonical import Provenance
from racing.common.config import load_config
from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingReader, RecordingWriter, ReplayBuffer
from racing.sampler.buffers.shm import ShmBlockSpec, ShmBuffer
from racing.sampler.decoders.maps.ac import AC_SPEC
from racing.sampler.decoders.maps.ac_standings import app_cars
from racing.sampler.decoders.maps.ac_structs import AcAppBlock, AcAppCar, AcGraphics, parse_block
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler

from tests.test_phase4_ac import _FakeShm, ac_graphics, ac_physics, ac_static

APP_DIR = Path(__file__).resolve().parents[1] / "integrations" / "assettocorsa" / "apps" / "python" / "AiRaceEngineer"
RACE = 2  # AC graphics.session


def _load(path: Path, name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def app_block(cars: list[dict], *, sequence: int = 2, focused: int = 0, version: int = 1) -> bytes:
    """cars: dicts with carId, name, laps, spline, rt (realtime pos), lb (leaderboard pos), ..."""
    b = AcAppBlock()
    b.version, b.sequence, b.numCars, b.focusedCar = version, sequence, len(cars), focused
    for i, c in enumerate(cars):
        car = b.cars[i]
        car.carId = c.get("carId", i)
        car.driverName = c.get("name", f"Driver {i}").encode("utf-8")
        car.carModel = b"ks_car"
        car.lapCount = c.get("laps", 0)
        car.lastLapMs = c.get("last", 0)
        car.bestLapMs = c.get("best", 0)
        car.lapInvalid = 1 if c.get("invalid") else 0
        car.inPitline = 1 if c.get("pit") else 0
        car.connected = 0 if c.get("disconnected") else 1
        car.leaderboardPos = c.get("lb", i)
        car.realtimePos = c.get("rt", i)
        car.spline = c.get("spline", 0.0)
    return bytes(b)


def race_graphics(i: int, *, laps: int = 1, cur_ms: int = 30000, flag: int = 0, total: int = 5, **kw) -> bytes:
    g = AcGraphics.from_buffer_copy(
        ac_graphics(packet_id=i, session=RACE, completed_laps=laps, cur_ms=cur_ms, flag=flag, **kw)
    )
    g.numberOfLaps = total
    return bytes(g)


class _Decode:
    def __init__(self, app: bool = True) -> None:
        self.decoder = AC_SPEC.with_app(app).build_decoder()
        self.slots: dict[str, RawSlot] = {}
        self.seq = 0

    def __call__(self, ts: float, **channels: bytes):
        for ch, data in channels.items():
            self.seq += 1
            self.slots[ch] = RawSlot(ch, data, ts, self.seq)
        return self.decoder.decode(RawSnapshot(ts, dict(self.slots)))


# ---------------------------------------------------------------------------- the app


class AppSourceTests(unittest.TestCase):
    def test_layout_matches_sampler(self) -> None:
        mod = _load(APP_DIR / "airaceengineer_block.py", "airaceengineer_block_test")
        app_fields, offset = [], 0
        for name, fmt in mod.CAR_FIELDS:
            size = struct.calcsize("<" + fmt)
            app_fields.append((name, offset, size))
            offset += size
        our_fields = [(n, getattr(AcAppCar, n).offset, getattr(AcAppCar, n).size) for n, *_ in AcAppCar._fields_]
        self.assertEqual(app_fields, our_fields)
        self.assertEqual(mod.CAR.size, ctypes.sizeof(AcAppCar))
        self.assertEqual(mod.HEADER.size, AcAppBlock.cars.offset)
        self.assertEqual(mod.SEQUENCE_OFFSET, AcAppBlock.sequence.offset)
        self.assertEqual(mod.BLOCK_SIZE, ctypes.sizeof(AcAppBlock))
        self.assertEqual(mod.BLOCK_VERSION, 1)
        self.assertEqual("Local\\" + mod.BLOCK_NAME, AC_SPEC.with_app().block_specs()["cars"].name)

    def test_app_source_is_python33_compatible(self) -> None:
        # AC's embedded Python 3.3 has struct and mmap built in but ships no _ctypes.pyd.
        allowed_imports = {"ac", "acsys", "mmap", "os", "sys", "struct", "airaceengineer_block"}
        banned = (ast.JoinedStr, ast.NamedExpr, ast.AnnAssign, ast.AsyncFunctionDef, ast.Await, ast.Match)
        for path in APP_DIR.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertLessEqual({a.name for a in node.names}, allowed_imports, path.name)
                if isinstance(node, ast.ImportFrom):
                    self.assertIn(node.module, allowed_imports, path.name)
                self.assertNotIsInstance(node, banned, f"{path.name}:{getattr(node, 'lineno', '?')}")
                if isinstance(node, ast.FunctionDef):
                    self.assertIsNone(node.returns, f"{path.name}: return annotation")
                    self.assertFalse([a for a in node.args.args if a.annotation], f"{path.name}: annotation")

    def test_app_writes_all_cars_with_stubbed_ac(self) -> None:
        cars = [
            dict(name="Player One", laps=3, lt=12000, last=91000, best=90500, inv=True, pitline=False,
                 lb=1, rt=0, spline=0.42),
            dict(name="Rival Two", laps=3, lt=13000, last=90800, best=90100, inv=False, pitline=True,
                 lb=0, rt=1, spline=0.40),
        ]
        cs = types.SimpleNamespace(LapCount=1, LapTime=2, LastLap=3, BestLap=4, LapInvalidated=5,
                                   NormalizedSplinePosition=6, SpeedMS=7, WorldPosition=8)
        keys = {1: "laps", 2: "lt", 3: "last", 4: "best", 5: "inv", 6: "spline"}

        def get_car_state(i, what):
            if what == cs.SpeedMS:
                return 50.0
            if what == cs.WorldPosition:
                return (1.0, 2.0, 3.0)
            return cars[i][keys[what]]

        ac = types.SimpleNamespace(
            getCarsCount=lambda: 2,
            getCarName=lambda i: "ks_car" if i < 2 else "-1",
            getDriverName=lambda i: cars[i]["name"],
            getCarState=get_car_state,
            isCarInPitline=lambda i: cars[i]["pitline"],
            isCarInPit=lambda i: False,
            isConnected=lambda i: True,
            getCarLeaderboardPosition=lambda i: cars[i]["lb"],
            getCarRealTimeLeaderboardPosition=lambda i: cars[i]["rt"],
            getFocusedCar=lambda: 0,
            newApp=lambda name: 1, setTitle=lambda *a: None, setSize=lambda *a: None,
            addLabel=lambda *a: 2, setPosition=lambda *a: None, setText=lambda *a: None,
            log=lambda *a: None,
        )
        saved = {k: sys.modules.get(k) for k in ("ac", "acsys")}
        sys.modules["ac"], sys.modules["acsys"] = ac, types.SimpleNamespace(CS=cs)
        try:
            app = _load(APP_DIR / "AiRaceEngineer.py", "airaceengineer_app_test")
            size = ctypes.sizeof(AcAppBlock)
            app.mmap = types.SimpleNamespace(mmap=lambda _f, n, _tag: mmap.mmap(-1, n))  # no named mapping
            app.acMain("1.16")
            app.acUpdate(0.01)  # below the write interval
            mm = app._state["mm"]
            self.assertEqual(struct.unpack_from("<i", mm, 4)[0], 0)
            app.acUpdate(0.06)
            raw = bytes(mm[:size])
            app.acShutdown()
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        block = parse_block(AcAppBlock, raw)
        self.assertEqual((block.version, block.numCars, block.sequence % 2), (1, 2, 0))
        out = app_cars(block, use_realtime=True)
        self.assertEqual(out[0].name, "Player One")
        self.assertEqual((out[0].position, out[1].position), (1, 2))  # 0-based realtime board -> 1-based
        self.assertTrue(out[0].current_invalid)
        self.assertTrue(out[1].in_pits)
        self.assertEqual((out[0].laps, out[0].last_ms, out[0].best_ms), (3, 91000, 90500))


# ---------------------------------------------------------------------------- buffer


class SeqlockTests(unittest.TestCase):
    def test_odd_sequence_is_a_torn_read(self) -> None:
        shm = _FakeShm()
        buf = ShmBuffer({"cars": ShmBlockSpec("app", 16, 4, seqlock=True)}, opener=shm.opener, clock=lambda: 1.0)
        shm.data["app"] = struct.pack("<4i", 1, 3, 0, 0)  # writing
        buf.open()
        self.assertNotIn("cars", buf.snapshot().slots)
        self.assertEqual(buf.torn_reads, 3)
        shm.data["app"] = struct.pack("<4i", 1, 4, 0, 0)
        self.assertIn("cars", buf.snapshot().slots)

    def test_missing_app_only_drops_its_channel(self) -> None:
        shm = _FakeShm()
        specs = AC_SPEC.with_app().block_specs()
        shm.data[specs["graphics"].name] = ac_graphics(packet_id=1)
        buf = ShmBuffer(specs, opener=shm.opener, clock=lambda: 1.0)
        with self.assertLogs("racing.sampler.shm", level="INFO") as logs:
            buf.open()
        self.assertTrue(any("install_ac_app" in line for line in logs.output))
        self.assertEqual(set(buf.snapshot().slots), {"graphics"})

    def test_registry_and_config(self) -> None:
        cfg = load_config().sampler
        self.assertTrue(cfg.ac_app.enabled)
        profile = default_registry().get("ac")
        self.assertIn("cars", profile.build_live_buffer(cfg).blocks)
        self.assertTrue(profile.composite_enabled(cfg))
        cfg.ac_app.enabled = False
        self.assertNotIn("cars", profile.build_live_buffer(cfg).blocks)
        acc_shm = default_registry().get("acc").build_live_buffer(cfg).buffers[0]  # ACC: never the AC app
        self.assertNotIn("cars", acc_shm.blocks)


# ---------------------------------------------------------------------------- decoder


class AppDecoderTests(unittest.TestCase):
    def test_capabilities_follow_app_switch(self) -> None:
        on = AC_SPEC.with_app().build_decoder().capabilities()
        off = AC_SPEC.build_decoder().capabilities()
        for path in ("standings.entries", "standings.player_car_index", "own_car.current_lap_invalid"):
            self.assertEqual(on[path], Provenance.NATIVE)
            self.assertEqual(off[path], Provenance.UNAVAILABLE)

    def test_standings_from_app_block(self) -> None:
        dec = _Decode()
        f = dec(
            0.0,
            static=ac_static(),
            physics=ac_physics(packet_id=1),
            graphics=race_graphics(1, laps=1, position=2),
            cars=app_block([
                dict(name="Me", laps=1, spline=0.50, rt=1, lb=1, last=66000, best=66000),
                dict(name="Leader", laps=1, spline=0.52, rt=0, lb=0, best=65000, pit=True),
                dict(name="Gone", laps=1, spline=0.1, rt=2, lb=2, disconnected=True),
            ]),
        )
        st = f.standings
        self.assertEqual(st.player_car_index, 0)
        self.assertEqual([(e.position, e.driver_name) for e in st.entries], [(1, "Leader"), (2, "Me")])
        self.assertTrue(st.entries[0].in_pits)
        self.assertEqual(st.entries[1].best_lap_ms, 66000)
        self.assertEqual(f.own_car.position, 2)  # from the app, not AC's at-the-line position
        self.assertAlmostEqual(st.entries[1].lap_distance_m, 2025.2, places=1)  # AC track length from static
        self.assertFalse(f.own_car.current_lap_invalid)

    def test_realtime_board_ignored_at_start_and_outside_races(self) -> None:
        cars = [dict(name="Me", rt=1, lb=0), dict(name="Other", rt=0, lb=1)]
        dec = _Decode()
        f = dec(0.0, static=ac_static(), graphics=race_graphics(1, laps=0, cur_ms=2000), cars=app_block(cars))
        self.assertEqual(f.standings.entries[0].driver_name, "Me")  # first seconds: leaderboard order
        f = dec(1.0, graphics=race_graphics(2, laps=0, cur_ms=12000))
        self.assertEqual(f.standings.entries[0].driver_name, "Other")  # racing: real-time order
        dec2 = _Decode()
        f = dec2(0.0, static=ac_static(), graphics=ac_graphics(packet_id=1, session=0), cars=app_block(cars))
        self.assertEqual(f.standings.entries[0].driver_name, "Me")  # practice: leaderboard order

    def test_own_lap_validity_latched_by_app_lap(self) -> None:
        dec = _Decode()
        base = dict(static=ac_static(), physics=ac_physics(packet_id=1))
        f = dec(0.0, graphics=race_graphics(1, laps=2), cars=app_block([dict(laps=2, invalid=True)]), **base)
        self.assertTrue(f.own_car.current_lap_invalid)
        # app already on the next lap, shared memory not yet: lap 3 stays invalid
        f = dec(0.1, cars=app_block([dict(laps=3, invalid=False)], sequence=4))
        self.assertEqual(f.own_car.current_lap, 3)
        self.assertTrue(f.own_car.current_lap_invalid)
        f = dec(0.2, graphics=race_graphics(2, laps=3))
        self.assertFalse(f.own_car.current_lap_invalid)

    def test_leader_finishes_when_line_crossing_precedes_lap_count(self) -> None:
        # Seen in a real AC race: the spline wraps one app update before lapCount increments, so
        # the leader's crossing lands just before the session counts as over.
        from racing.sampler.decoders.standings import CarSample, StandingsTracker

        st = StandingsTracker()

        def feed(seq, t, car, laps, spline, pos, over):
            st.observe(CarSample(car, pos, laps, spline), seq, t, session_over=over)

        feed(1, 99.9, 1, 1, 0.999, 1, False)
        feed(1, 99.9, 2, 1, 0.97, 2, False)
        feed(2, 100.0, 1, 1, 0.001, 1, False)  # crossed, lap counter not yet
        feed(2, 100.0, 2, 1, 0.98, 2, False)
        feed(3, 100.05, 1, 2, 0.002, 1, True)  # now the session is over
        feed(3, 100.05, 2, 1, 0.99, 2, True)
        feed(4, 102.0, 2, 2, 0.001, 2, True)  # P2 finishes 2 s later
        feed(5, 103.0, 1, 1, 0.5, 1, True)  # leader teleported to the pits
        self.assertAlmostEqual(st.leader_finish_s, 99.95, delta=0.06)
        # P2 crosses at ~101.82 s (interpolated between 100.05 s at 0.99 and 102.0 s at 2.001)
        self.assertAlmostEqual(st.gaps.gap(2, 1), 101.82 - 99.95, delta=0.05)
        self.assertTrue(st.gaps.is_frozen(1))

    def test_ac_lap_validity_rules(self) -> None:
        # Mirrors the recordings: AC's LapInvalidated stays 0; tyres out and BestLap tell instead.
        from racing.sampler.decoders.maps.ac_standings import AcLapValidity

        v = AcLapValidity()
        v.update(laps=0, last_ms=None, best_ms=None, tyres_out=0)
        self.assertFalse(v.is_invalid(1))
        v.update(laps=0, last_ms=None, best_ms=None, tyres_out=3)  # cut T1: 3 tyres off
        v.update(laps=0, last_ms=None, best_ms=None, tyres_out=0)
        self.assertTrue(v.is_invalid(1))
        v.update(laps=1, last_ms=113336, best_ms=None, tyres_out=0)  # first lap not taken as best
        self.assertTrue(v.is_invalid(1))
        self.assertFalse(v.is_invalid(2))
        v.update(laps=1, last_ms=113336, best_ms=None, tyres_out=4)  # track limits on lap 2
        v.update(laps=2, last_ms=126355, best_ms=None, tyres_out=0)
        self.assertTrue(v.is_invalid(2))

        clean = AcLapValidity()
        clean.update(laps=0, last_ms=None, best_ms=None, tyres_out=3)  # brief excursion...
        clean.update(laps=1, last_ms=65329, best_ms=65329, tyres_out=0)  # ...but AC took the lap
        self.assertFalse(clean.is_invalid(1))
        clean.update(laps=2, last_ms=64000, best_ms=65329, tyres_out=0)  # faster, refused
        self.assertTrue(clean.is_invalid(2))
        clean.update(laps=3, last_ms=65329, best_ms=65329, tyres_out=0)  # ties best: live verdict
        self.assertFalse(clean.is_invalid(3))

    def test_lap_row_uses_verdict_settled_at_the_line(self) -> None:
        from racing.common.canonical import CanonicalFrame, OwnCarState
        from racing.sampler.sinks.laps import extract_completed_lap

        prev = CanonicalFrame(timestamp_s=0.0, own_car=OwnCarState(current_lap_invalid=False))
        frame = CanonicalFrame(timestamp_s=1.0, own_car=OwnCarState(last_lap_invalid=True))
        ctx = types.SimpleNamespace(prev_frame=prev, last_sector1_ms=None, last_sector2_ms=None,
                                    completed_lap_number=1, lap_fuel_start_kg=None, lap_position_start=None)
        self.assertFalse(extract_completed_lap(frame, ctx)["is_valid"])
        frame.own_car.last_lap_invalid = None  # sources without a verdict at the line: unchanged
        prev.own_car.current_lap_invalid = True
        self.assertFalse(extract_completed_lap(frame, ctx)["is_valid"])

    def test_wrong_version_is_ignored_and_logged(self) -> None:
        dec = _Decode()
        with self.assertLogs("racing.sampler.ac_standings", level="WARNING"):
            f = dec(0.0, static=ac_static(), graphics=race_graphics(1), cars=app_block([dict()], version=9))
        self.assertIsNone(f.standings)

    def test_without_app_block_degrades_like_before(self) -> None:
        dec = _Decode()
        f = dec(0.0, static=ac_static(), physics=ac_physics(packet_id=1), graphics=race_graphics(1))
        self.assertIsNone(f.standings)
        self.assertIsNone(f.own_car.current_lap_invalid)


# ---------------------------------------------------------------------------- end to end


def _write_app_race(path: Path) -> None:
    """5-lap race, 60 s laps: car 1 leads by 1.5 s, player (car 0) is 2nd, car 2 4 s behind.
    The player's lap 2 is invalid. Positions from the 0-based real-time board."""
    with RecordingWriter(path, game_id="ac", transport="composite") as w:
        seq = 0

        def put(ch: str, data: bytes, ts: float) -> None:
            nonlocal seq
            seq += 1
            w.write_slot(ch, data, ts, seq)

        put("static", ac_static(), 0.0)
        cars = ((0, 0.0, "Me"), (1, -1.5, "Leader"), (2, 4.0, "Back"))
        for i in range(1, 1250):
            ts = i * 0.25
            rows = []
            for idx, delay, name in cars:
                p = max(0.0, (ts - delay) / 60.0)
                laps = int(p)
                rows.append(dict(carId=idx, name=name, laps=laps, spline=p - laps,
                                 last=60000 if laps else 0, best=60000 if laps else 0,
                                 invalid=idx == 0 and laps == 1 and p - laps > 0.5))
            for rank, row in enumerate(sorted(rows, key=lambda r: -(r["laps"] + r["spline"]))):
                row["rt"] = row["lb"] = rank
            put("cars", app_block(sorted(rows, key=lambda r: r["carId"]), sequence=2 * i), ts)
            if i % 2 == 0:
                p = ts / 60.0
                put("physics", ac_physics(packet_id=1000 + i, fuel_l=40.0 - ts * 0.01), ts)
                put("graphics", race_graphics(i, laps=int(p), cur_ms=int((p - int(p)) * 60000),
                                              last_ms=60000 if int(p) else 0, distance=ts * 60.0,
                                              norm_pos=p - int(p), position=2), ts)


class EndToEndTests(unittest.TestCase):
    def test_app_replay_feeds_leaderboard_gaps_and_validity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "ac_app.rec"
            _write_app_race(rec)
            conn = connect_db(Path(tmp) / "t.db")
            apply_migrations(conn)
            try:
                buf = ReplayBuffer(rec, speed=0.0)
                header = RecordingReader(rec).read_header()
                Sampler(
                    buffer=buf,
                    decoder=default_registry().get("ac").decoder(composite=header.transport == "composite"),
                    conn=conn,
                    clock=lambda: buf.last_timestamp_s,
                ).run_replay()
                end = buf.last_timestamp_s
                laps = [tuple(r) for r in conn.execute(
                    "SELECT lap_number, driver_car_index, is_valid FROM laps ORDER BY lap_number")]
                self.assertEqual(laps[:3], [(1, 0, 1), (2, 0, 0), (3, 0, 1)])
                with LocalHarness.from_db(conn, clock=lambda: end, stale_threshold_s=1e9) as h:
                    board = h.call("get_leaderboard", {})
                    self.assertTrue(board.available, board.reason)
                    self.assertIn("Leader", json.dumps(board.data))
                    ahead = h.call("get_gap_to", {"target": "ahead"}).data
                    behind = h.call("get_gap_to", {"target": "behind"}).data
                    self.assertAlmostEqual(ahead["gap_s"], 1.5, delta=0.05)
                    self.assertAlmostEqual(behind["gap_s"], 4.0, delta=0.05)
            finally:
                conn.close()

    def test_shm_only_ac_recording_keeps_old_decoder(self) -> None:
        caps = default_registry().get("ac").decoder(composite=False).capabilities()
        self.assertEqual(caps["standings.entries"], Provenance.UNAVAILABLE)


# ---------------------------------------------------------------------------- devtools


class DevtoolsTests(unittest.TestCase):
    def test_probe_reports_app_block(self) -> None:
        from racing.devtools.record import SHM_GAME_BLOCKS, probe_shm

        blocks = SHM_GAME_BLOCKS["ac"]
        data = {blocks["cars"]: app_block([dict(), dict()], sequence=10, focused=0)}
        report = probe_shm(blocks, reader=data.get)
        self.assertEqual(
            {k: report["cars"][k] for k in ("found", "version", "sequence", "num_cars")},
            {"found": True, "version": 1, "sequence": 10, "num_cars": 2},
        )
        self.assertFalse(report["graphics"]["found"])

    def test_recorder_skips_mid_write_copies_and_marks_composite(self) -> None:
        from racing.devtools.record import record_shm

        copies = iter([app_block([dict()], sequence=3), app_block([dict()], sequence=4)])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ac.rec"
            record_shm(
                block_names={"cars": "app"},
                output_path=out,
                game_id="ac",
                hz=500.0,
                duration_s=0.02,
                reader=lambda _name: next(copies, None),
            )
            header, records = RecordingReader(out).read_all()
        self.assertEqual(header.transport, "composite")
        self.assertEqual([struct.unpack_from("<i", r.data, 4)[0] for r in records], [4])

    def test_installer_finds_ac_and_copies_app(self) -> None:
        from racing.devtools.install_ac_app import APP_NAME, find_ac, install

        with tempfile.TemporaryDirectory() as tmp:
            steam = Path(tmp) / "Steam"
            lib = Path(tmp) / "Library"
            (steam / "steamapps").mkdir(parents=True)
            (steam / "steamapps" / "libraryfolders.vdf").write_text(
                '"libraryfolders"\n{\n "0"\n {\n  "path" "%s"\n }\n}\n' % str(lib).replace("\\", "\\\\"),
                encoding="utf-8",
            )
            ac = lib / "steamapps" / "common" / "assettocorsa"
            (ac / "apps" / "python").mkdir(parents=True)
            self.assertEqual(find_ac([steam]), ac)
            stale = ac / "apps" / "python" / APP_NAME / "old.py"
            stale.parent.mkdir()
            stale.write_text("x")
            target = install(ac)
            self.assertTrue((target / "AiRaceEngineer.py").is_file())
            self.assertTrue((target / "airaceengineer_block.py").is_file())
            self.assertFalse(stale.exists())
            self.assertIsNone(find_ac([Path(tmp) / "nowhere"]))


if __name__ == "__main__":
    unittest.main()
