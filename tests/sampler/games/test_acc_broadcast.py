"""ACC broadcasting API (UDP) + CompositeBuffer tests, all on synthetic packets.

Covers the wire format, the client handshake, merging with shared memory, standings, gaps,
own-lap validity, the recorder's composite mode and an end-to-end replay through the tools.
"""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.app.harness.records import EventRecord
from racing.common.canonical import Provenance
from racing.common.config import load_config
from racing.common.db import apply_migrations, connect_db
from racing.sampler.buffers.acc_broadcast import (
    AccBroadcastBuffer,
    classify_broadcast,
    resolve_client_settings,
)
from racing.sampler.buffers.composite import ChannelCollisionError, CompositeBuffer
from racing.sampler.buffers.replay import RecordingReader, ReplayBuffer
from racing.sampler.buffers.shm import ShmBlockSpec
from racing.sampler.decoders.components.lap_validity import LapValidityLatch
from racing.sampler.games.ac.acc import ACC_SPEC
from racing.sampler.games.ac.broadcast import SplineGapTracker, car_sample
from racing.sampler.protocols import acc_broadcast as bc
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler
from tests.support import acc_broadcast_server as srv
from tests.support.acc import acc_physics, acc_static
from tests.support.acc_broadcast import (
    BACKMARKER,
    PLAYER,
    RIVAL,
    TRACK_M,
    Clock,
    FakeSocket,
    StaticBuffer,
    car_update,
    decode_acc_broadcast,
    entry_car,
    entry_list,
    graphics_with_player,
    realtime,
    track,
    udp_car_slots,
    write_composite_race,
)

# ---------------------------------------------------------------------------- builders
















# ---------------------------------------------------------------------------- protocol


class ProtocolTests(unittest.TestCase):
    def test_inbound_round_trips(self) -> None:
        messages = [
            bc.RegistrationResult(3, True, False, ""),
            bc.parse_message(realtime()),
            bc.parse_message(car_update(PLAYER, position=2, laps=4, spline=0.25, best=92000, last=93000)),
            bc.EntryList(1, (PLAYER, RIVAL)),
            bc.parse_message(entry_car(RIVAL, "Ana", "Silva", "SIL")),
            bc.TrackData(1, "brands_hatch", 7, TRACK_M),
            bc.BroadcastEvent(5, "lap done", 12345, RIVAL),
        ]
        encoders = {
            bc.RegistrationResult: srv.encode_registration_result,
            bc.RealtimeUpdate: srv.encode_realtime_update,
            bc.CarUpdate: srv.encode_car_update,
            bc.EntryList: srv.encode_entry_list,
            bc.EntryListCar: srv.encode_entry_list_car,
            bc.TrackData: srv.encode_track_data,
            bc.BroadcastEvent: srv.encode_broadcast_event,
        }
        for msg in messages:
            self.assertEqual(bc.parse_message(encoders[type(msg)](msg)), msg)

    def test_car_update_fields(self) -> None:
        car = bc.parse_message(
            car_update(RIVAL, position=1, laps=2, spline=0.5, location=bc.CarLocation.PIT_ENTRY, last=91000)
        )
        assert isinstance(car, bc.CarUpdate)
        self.assertEqual((car.car_index, car.position, car.laps, car.gear), (RIVAL, 1, 2, 3))
        self.assertAlmostEqual(car.spline_position, 0.5)
        self.assertTrue(car.in_pits)
        self.assertEqual(car.last_lap.lap_time_ms, 91000)
        self.assertIsNone(car.best_session_lap.lap_time_ms)  # INT32_MAX = no time

    def test_driver_name_fallbacks(self) -> None:
        e = bc.parse_message(entry_car(1, "", "", "XYZ"))
        self.assertEqual(e.current_driver.display_name, "XYZ")
        e = bc.parse_message(entry_car(1, "Ana", "Silva"))
        self.assertEqual(e.current_driver.display_name, "Ana Silva")

    def test_bad_datagrams_raise_one_error_type(self) -> None:
        good = car_update(PLAYER, position=1, laps=0, spline=0.1)
        for data in (b"", b"\x63", good[:20], b"\x06\x01\x00\x01\xff\xff"):
            with self.assertRaises(bc.BroadcastParseError):
                bc.parse_message(data)

    def test_outbound_layout(self) -> None:
        reg = bc.encode_register("Eng", "asd", 250, "")
        self.assertEqual(reg[:2], bytes([1, 4]))
        self.assertEqual(reg[2:4], (3).to_bytes(2, "little"))
        self.assertEqual(reg[4:7], b"Eng")
        self.assertEqual(bc.encode_request_entry_list(7), b"\x0a\x07\x00\x00\x00")
        self.assertEqual(bc.encode_request_track_data(7), b"\x0b\x07\x00\x00\x00")
        self.assertEqual(bc.encode_unregister(7), b"\x09\x07\x00\x00\x00")

    def test_classify_channels(self) -> None:
        self.assertEqual(classify_broadcast(car_update(12, position=1, laps=0, spline=0.0)), ("udp.car.12", False))
        self.assertEqual(classify_broadcast(entry_car(12, "a", "b")), ("udp.entry.12", False))
        self.assertEqual(classify_broadcast(realtime()), ("udp.realtime", False))
        self.assertEqual(
            classify_broadcast(srv.encode_broadcast_event(bc.BroadcastEvent(5, "", 0, 1))), ("udp.event", True)
        )
        self.assertIsNone(classify_broadcast(b"\x63abc"))

    def test_broadcasting_json_utf16_and_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broadcasting.json"
            path.write_text(
                json.dumps({"updListenerPort": 9123, "connectionPassword": "pw", "commandPassword": "cmd"}),
                encoding="utf-16",
            )
            self.assertEqual(
                resolve_client_settings(port=None, password=None, command_password=None, settings_path=path),
                (9123, "pw", "cmd", []),
            )
            # explicit config values win over the file
            port, pw, _, _ = resolve_client_settings(
                port=9500, password="x", command_password=None, settings_path=path
            )
            self.assertEqual((port, pw), (9500, "x"))

            path.write_text(json.dumps({"updListenerPort": 0, "connectionPassword": "asd"}), encoding="utf-16")
            port, _, _, warnings = resolve_client_settings(
                port=None, password=None, command_password=None, settings_path=path
            )
            self.assertEqual(port, bc.DEFAULT_BROADCASTING_PORT)
            self.assertIn("disabled", warnings[0])

            port, pw, _, warnings = resolve_client_settings(
                port=None, password=None, command_password=None, settings_path=Path(tmp) / "missing.json"
            )
            self.assertEqual((port, pw), (9000, "asd"))
            self.assertIn("not found", warnings[0])


class ConfigTests(unittest.TestCase):
    def test_acc_broadcast_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.yaml"
            path.write_text(
                "sampler:\n  games:\n    acc:\n      broadcast:\n        port: auto\n        password: ''\n        update_ms: 100\n",
                encoding="utf-8",
            )
            cfg = load_config(path).sampler.games.acc.broadcast
            self.assertTrue(cfg.enabled)
            self.assertIsNone(cfg.port)
            self.assertEqual(cfg.password, "")  # an empty password is a real value, not auto
            self.assertIsNone(cfg.command_password)
            self.assertEqual(cfg.update_ms, 100)
            path.write_text("sampler:\n  games:\n    acc:\n      broadcast:\n        port: 70000\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(path)
        self.assertTrue(load_config().sampler.games.acc.broadcast.enabled)


# ---------------------------------------------------------------------------- client buffer






class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sock = FakeSocket()
        self.clock = Clock()
        self.buf = AccBroadcastBuffer(
            socket_factory=lambda: self.sock,
            start_thread=False,
            clock=self.clock,
            monotonic=self.clock,
        )

    def kinds(self) -> list[int]:
        return [d[0] for d in self.sock.sent]

    def register(self) -> None:
        self.buf.handle_datagram(srv.encode_registration_result(bc.RegistrationResult(42, True, False, "")))

    def test_register_retry_then_requests(self) -> None:
        self.buf.open()
        self.assertEqual(self.kinds(), [bc.Outbound.REGISTER])
        self.clock.t += 1.0
        self.buf.pump()
        self.assertEqual(len(self.sock.sent), 1)  # not yet
        self.clock.t += 1.5
        self.buf.pump()
        self.assertEqual(self.kinds(), [bc.Outbound.REGISTER] * 2)
        self.register()
        self.assertTrue(self.buf.registered)
        self.assertEqual(self.kinds()[2:], [bc.Outbound.REQUEST_ENTRY_LIST, bc.Outbound.REQUEST_TRACK_DATA])
        self.assertEqual(self.sock.sent[2], bc.encode_request_entry_list(42))
        self.buf.pump()
        self.assertEqual(len(self.sock.sent), 4)  # registered: no more register requests

    def test_unknown_car_requests_entry_list_throttled(self) -> None:
        self.buf.open()
        self.register()
        self.buf.handle_datagram(entry_list(PLAYER))
        n = len(self.sock.sent)
        self.buf.handle_datagram(car_update(PLAYER, position=1, laps=0, spline=0.1))
        self.assertEqual(len(self.sock.sent), n)  # known car
        self.clock.t += 2.0
        self.buf.handle_datagram(car_update(RIVAL, position=2, laps=0, spline=0.1))
        self.buf.handle_datagram(car_update(RIVAL, position=2, laps=0, spline=0.1))
        self.assertEqual(self.kinds()[n:], [bc.Outbound.REQUEST_ENTRY_LIST])

    def test_session_change_refreshes_entry_list_and_track(self) -> None:
        self.buf.open()
        self.register()
        self.buf.handle_datagram(realtime(session_index=0))
        n = len(self.sock.sent)
        self.buf.handle_datagram(realtime(session_index=0))
        self.assertEqual(len(self.sock.sent), n)
        self.buf.handle_datagram(realtime(session_index=1))
        self.assertEqual(self.kinds()[n:], [bc.Outbound.REQUEST_ENTRY_LIST, bc.Outbound.REQUEST_TRACK_DATA])

    def test_silence_reregisters_and_close_unregisters(self) -> None:
        self.buf.open()
        self.register()
        self.clock.t += 5.0
        self.buf.pump()
        self.assertFalse(self.buf.registered)
        self.assertEqual(self.kinds()[-2:], [bc.Outbound.UNREGISTER, bc.Outbound.REGISTER])
        self.register()
        self.buf.close()
        self.assertEqual(self.sock.sent[-1], bc.encode_unregister(42))
        self.assertTrue(self.sock.closed)

    def test_refused_registration_logs_once(self) -> None:
        self.buf.open()
        refused = srv.encode_registration_result(bc.RegistrationResult(0, False, True, "wrong password"))
        with self.assertLogs("racing.sampler.acc_broadcast", level=logging.ERROR) as logs:
            self.buf.handle_datagram(refused)
            self.buf.handle_datagram(refused)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("wrong password", logs.output[0])
        self.assertFalse(self.buf.registered)

    def test_slots_events_and_hook(self) -> None:
        seen: list[tuple[str, bool]] = []
        self.buf.on_datagram = lambda ch, ev, _d, _t: seen.append((ch, ev))
        self.buf.open()
        self.register()
        self.buf.handle_datagram(car_update(PLAYER, position=1, laps=0, spline=0.1))
        self.buf.handle_datagram(srv.encode_broadcast_event(bc.BroadcastEvent(5, "lap", 1, PLAYER)))
        self.buf.handle_datagram(b"\x03\x00")  # truncated: dropped, not stored
        snap = self.buf.snapshot()
        self.assertEqual(set(snap.slots), {"udp.registration", f"udp.car.{PLAYER}"})
        self.assertEqual([e.channel for e in snap.events], ["udp.event"])
        self.assertEqual(self.buf.snapshot().events, ())
        self.assertEqual(seen[-1], ("udp.event", True))
        self.assertEqual(len(seen), 3)

    def test_real_socket_survives_closed_port(self) -> None:
        # Sending to a port nobody listens on must not kill the client (WSAECONNRESET on Windows).
        buf = AccBroadcastBuffer(port=1, register_interval_s=0.05)
        buf.open()
        try:
            import time as _t

            _t.sleep(0.4)
            self.assertTrue(buf.is_running)
        finally:
            buf.close()


# ---------------------------------------------------------------------------- composite




class CompositeTests(unittest.TestCase):
    def test_merges_slots_and_events(self) -> None:
        a = StaticBuffer({"graphics": b"g"}, ts=1.0)
        a.events = []
        b = StaticBuffer({"udp.realtime": b"r"}, ts=2.0)
        with CompositeBuffer([a, b]) as comp:
            snap = comp.snapshot()
        self.assertEqual(set(snap.slots), {"graphics", "udp.realtime"})
        self.assertEqual(snap.timestamp_s, 2.0)
        self.assertEqual(len(snap.events), 1)
        self.assertTrue(a.closed and b.closed)

    def test_collision_fails_fast(self) -> None:
        comp = CompositeBuffer([StaticBuffer({"graphics": b"1"}), StaticBuffer({"graphics": b"2"})])
        comp.open()
        with self.assertRaises(ChannelCollisionError):
            comp.snapshot()

    def test_optional_buffer_failure_keeps_shm(self) -> None:
        shm = StaticBuffer({"graphics": b"g"})
        with self.assertLogs("racing.sampler.composite", level=logging.ERROR):
            comp = CompositeBuffer([shm, StaticBuffer({}, fail=True)], required=[True, False])
            comp.open()
        self.assertEqual(set(comp.snapshot().slots), {"graphics"})
        with self.assertRaises(OSError):
            CompositeBuffer([StaticBuffer({}, fail=True)]).open()

    def test_registry_builds_composite_only_when_enabled(self) -> None:
        cfg = load_config().sampler
        profile = default_registry().get("acc")
        buf = profile.build_live_buffer(cfg)
        self.assertIsInstance(buf, CompositeBuffer)
        self.assertIsInstance(buf.buffers[1], AccBroadcastBuffer)
        cfg.games.acc.broadcast.enabled = False
        self.assertNotIsInstance(profile.build_live_buffer(cfg), CompositeBuffer)
        self.assertFalse(profile.composite_enabled(cfg))


# ---------------------------------------------------------------------------- gaps and validity


class GapTrackerTests(unittest.TestCase):
    def test_constant_speed_gap(self) -> None:
        tracker = SplineGapTracker()
        lap_s = 100.0
        for i in range(0, 1200):
            t = i * 0.25
            for car, delay in ((1, 0.0), (2, 2.0)):
                p = max(0.0, (t - delay) / lap_s)
                tracker.update(car, int(p), p - int(p), t)
        self.assertAlmostEqual(tracker.gap(2, 1), 2.0, delta=0.05)
        self.assertIsNone(tracker.gap(1, 2))  # car 2 never reached car 1's progress

    def test_lapped_car_gap_exceeds_a_lap(self) -> None:
        tracker = SplineGapTracker()
        for i in range(0, 1600):
            t = i * 0.25
            for car, delay in ((1, 0.0), (3, 130.0)):
                p = max(0.0, (t - delay) / 100.0)
                tracker.update(car, int(p), p - int(p), t)
        self.assertAlmostEqual(tracker.gap(3, 1), 130.0, delta=0.1)

    def test_line_crossing_skew_is_absorbed(self) -> None:
        tracker = SplineGapTracker()
        tracker.update(1, 0, 0.98, 0.0)
        tracker.update(1, 1, 0.99, 0.25)  # lap counter wrapped before the spline did
        tracker.update(1, 1, 0.01, 0.5)
        self.assertAlmostEqual(tracker.progress(1), 1.01)


class ValidityLatchTests(unittest.TestCase):
    def car(self, laps: int, current_invalid: bool, last_invalid: bool = False, last: int | None = 90000):
        return car_sample(bc.parse_message(
            car_update(PLAYER, position=1, laps=laps, spline=0.5, current_invalid=current_invalid,
                       last=last, last_invalid=last_invalid)
        ))

    def test_invalid_sticks_and_is_keyed_by_broadcast_lap(self) -> None:
        latch = LapValidityLatch()
        latch.update(self.car(0, False, last=None))
        self.assertFalse(latch.is_invalid(1))
        latch.update(self.car(0, True, last=None))
        latch.update(self.car(0, False, last=None))  # still invalid
        self.assertTrue(latch.is_invalid(1))
        # UDP already on lap 2 while shared memory still says lap 1: lap 1 keeps its verdict.
        latch.update(self.car(1, False))
        self.assertTrue(latch.is_invalid(1))
        self.assertFalse(latch.is_invalid(2))
        self.assertIsNone(latch.is_invalid(5))

    def test_last_lap_invalid_flag_marks_completed_lap(self) -> None:
        latch = LapValidityLatch()
        latch.update(self.car(1, False, last_invalid=True))
        self.assertTrue(latch.is_invalid(1))


# ---------------------------------------------------------------------------- decoder






class DecoderTests(unittest.TestCase):
    def test_capabilities_follow_broadcast_switch(self) -> None:
        on = ACC_SPEC.with_broadcast().build_decoder().capabilities()
        off = ACC_SPEC.build_decoder().capabilities()
        for path in ("standings.entries", "standings.player_car_index", "own_car.current_lap_invalid",
                     "session.track_length_m", "own_car.lap_distance_m"):
            self.assertEqual(on[path], Provenance.NATIVE, path)
            self.assertEqual(off[path], Provenance.UNAVAILABLE, path)

    def test_standings_from_broadcast(self) -> None:
        dec = decode_acc_broadcast()
        dec(
            0.0,
            static=acc_static(),
            physics=acc_physics(packet_id=1),
            graphics=graphics_with_player(packet_id=1, completed_laps=2, position=2),
            udp__realtime=realtime(),
            udp__track=track(),
            udp__entry_list=entry_list(PLAYER, RIVAL, BACKMARKER),
            **{f"udp__entry__{RIVAL}": entry_car(RIVAL, "Ana", "Silva"),
               f"udp__entry__{PLAYER}": entry_car(PLAYER, "Max", "Driver")},
        )
        f = dec(
            0.5,
            graphics=graphics_with_player(packet_id=2, completed_laps=2, position=2),
            **udp_car_slots(**{
                str(PLAYER): car_update(PLAYER, position=2, laps=2, spline=0.5, best=91000, last=92000),
                str(RIVAL): car_update(RIVAL, position=1, laps=2, spline=0.52, best=90500,
                                       location=bc.CarLocation.PITLANE),
                str(BACKMARKER): car_update(BACKMARKER, position=3, laps=1, spline=0.9),
            }),
        )
        st = f.standings
        self.assertEqual(st.player_car_index, PLAYER)
        self.assertEqual([e.car_index for e in st.entries], [RIVAL, PLAYER, BACKMARKER])
        rival, me, back = st.entries
        self.assertEqual(rival.driver_name, "Ana Silva")
        self.assertIsNone(back.driver_name)  # no entry-list car yet
        self.assertTrue(rival.in_pits)
        self.assertEqual((me.current_lap, me.best_lap_ms, me.last_lap_ms), (3, 91000, 92000))
        self.assertAlmostEqual(me.lap_distance_m, 1950.0)
        self.assertEqual(rival.gap_to_leader_s, 0.0)
        self.assertEqual(f.session.track_length_m, float(TRACK_M))
        self.assertAlmostEqual(f.own_car.lap_distance_m, 1950.0)
        self.assertIn("standings", f.freshness)

    def test_stale_and_unlisted_cars_are_dropped(self) -> None:
        dec = decode_acc_broadcast()
        dec(0.0, static=acc_static(), graphics=graphics_with_player(packet_id=1), udp__realtime=realtime(),
            udp__entry_list=entry_list(PLAYER, RIVAL),
            **udp_car_slots(**{str(RIVAL): car_update(RIVAL, position=1, laps=0, spline=0.1),
                      str(BACKMARKER): car_update(BACKMARKER, position=3, laps=0, spline=0.1)}))
        f = dec(10.0, graphics=graphics_with_player(packet_id=2),
                **udp_car_slots(**{str(PLAYER): car_update(PLAYER, position=2, laps=0, spline=0.2)}))
        # BACKMARKER is not in the entry list, RIVAL has not updated for 10 s
        self.assertEqual([e.car_index for e in f.standings.entries], [PLAYER])

    def test_focused_car_fallback_when_player_id_unknown(self) -> None:
        dec = decode_acc_broadcast()
        f = dec(0.0, static=acc_static(), graphics=graphics_with_player(99, packet_id=1),
                udp__realtime=realtime(focused=RIVAL),
                **udp_car_slots(**{str(RIVAL): car_update(RIVAL, position=1, laps=0, spline=0.1)}))
        self.assertEqual(f.standings.player_car_index, RIVAL)

    def test_lap_validity_follows_shm_lap(self) -> None:
        dec = decode_acc_broadcast()
        base = dict(static=acc_static(), physics=acc_physics(packet_id=1), udp__realtime=realtime())
        f = dec(0.0, graphics=graphics_with_player(packet_id=1, completed_laps=0), **base,
                **udp_car_slots(**{str(PLAYER): car_update(PLAYER, position=1, laps=0, spline=0.3)}))
        self.assertFalse(f.own_car.current_lap_invalid)
        f = dec(0.5, graphics=graphics_with_player(packet_id=2, completed_laps=0),
                **udp_car_slots(**{str(PLAYER): car_update(PLAYER, position=1, laps=0, spline=0.6, current_invalid=True)}))
        self.assertTrue(f.own_car.current_lap_invalid)
        # UDP crosses the line first; shared memory is still on lap 1 -> still invalid
        f = dec(1.0, **udp_car_slots(**{str(PLAYER): car_update(PLAYER, position=1, laps=1, spline=0.01,
                                                        last=90000, last_invalid=True)}))
        self.assertEqual(f.own_car.current_lap, 1)
        self.assertTrue(f.own_car.current_lap_invalid)
        f = dec(1.1, graphics=graphics_with_player(packet_id=3, completed_laps=1))
        self.assertEqual(f.own_car.current_lap, 2)
        self.assertFalse(f.own_car.current_lap_invalid)

    def test_restart_resets_validity_even_with_the_same_broadcast_session(self) -> None:
        # A restart keeps ACC's broadcast session index; shared memory sees it (distance drops),
        # so the new session's lap 1 must not inherit the old lap 1's cut.
        dec = decode_acc_broadcast()
        base = dict(static=acc_static(), physics=acc_physics(packet_id=1), udp__realtime=realtime(session_index=0))
        f = dec(0.0, graphics=graphics_with_player(packet_id=1, distance=2000.0), **base,
                **udp_car_slots(**{str(PLAYER): car_update(PLAYER, position=1, laps=0, spline=0.6, current_invalid=True)}))
        self.assertTrue(f.own_car.current_lap_invalid)
        first_uid = f.session.session_uid
        f = dec(1.0, graphics=graphics_with_player(packet_id=2, distance=10.0), udp__realtime=realtime(session_index=0),
                **udp_car_slots(**{str(PLAYER): car_update(PLAYER, position=1, laps=0, spline=0.01)}))
        self.assertNotEqual(f.session.session_uid, first_uid)
        self.assertFalse(f.own_car.current_lap_invalid)

    def test_qualifying_gaps_are_best_lap_deltas(self) -> None:
        dec = decode_acc_broadcast()
        f = dec(0.0, static=acc_static(), graphics=graphics_with_player(packet_id=1, session=1),
                udp__realtime=realtime(session_type=4),
                **udp_car_slots(**{str(RIVAL): car_update(RIVAL, position=1, laps=3, spline=0.1, best=90000),
                          str(PLAYER): car_update(PLAYER, position=2, laps=2, spline=0.7, best=90750)}))
        self.assertEqual(f.standings.entries[1].gap_to_leader_s, 0.75)
        self.assertEqual(f.standings.entries[1].gap_to_car_ahead_s, 0.75)

    def test_gaps_freeze_at_each_finish_after_session_over(self) -> None:
        dec = decode_acc_broadcast()

        # The clock runs out at 190 s; the leader finishes at 200 s and is teleported to the pits.
        # PLAYER finishes 3 s later. BACKMARKER (a lap down) crosses at 198 s, before the leader
        # finished, so it must do one more (slow, 120 s) lap and finishes at 318 s.
        def progress(idx: int, t: float) -> float:
            if idx == RIVAL:
                return t / 100.0
            if idx == PLAYER:
                return max(0.0, (t - 3.0) / 100.0)
            return max(0.0, (t - 98.0) / 100.0) if t < 198.0 else 1.0 + (t - 198.0) / 120.0

        dec(0.0, static=acc_static(), graphics=graphics_with_player(packet_id=1), udp__realtime=realtime())
        for i in range(1, 1340):
            t = i * 0.25
            rt = bc.parse_message(realtime())
            rt = srv.encode_realtime_update(type(rt)(**{**rt.__dict__, "phase": 6 if t >= 190.0 else 5}))
            cars = {}
            for idx, pos in ((RIVAL, 1), (PLAYER, 2), (BACKMARKER, 3)):
                p = progress(idx, t)
                laps, spline = int(p), p - int(p)
                if idx == RIVAL and t >= 201.0:
                    laps, spline = 2, 0.95  # dropped in the pit lane after the flag
                if idx == PLAYER and t >= 204.0:
                    laps, spline = 2, 0.96
                cars[f"udp__car__{idx}"] = car_update(idx, position=pos, laps=laps, spline=spline)
            f = dec(t, udp__realtime=rt, **cars)
        gaps = {e.car_index: e.gap_to_leader_s for e in f.standings.entries}
        self.assertAlmostEqual(gaps[PLAYER], 3.0, delta=0.05)
        self.assertAlmostEqual(gaps[BACKMARKER], 118.0, delta=0.1)  # not frozen at the 198 s crossing

    def test_shm_status_off_still_passes_udp(self) -> None:
        dec = decode_acc_broadcast()
        f = dec(0.0, static=acc_static(), graphics=graphics_with_player(packet_id=1, status=0),
                udp__realtime=realtime(),
                **udp_car_slots(**{str(PLAYER): car_update(PLAYER, position=1, laps=0, spline=0.1)}))
        self.assertEqual(len(f.standings.entries), 1)


# ---------------------------------------------------------------------------- end to end




class EndToEndTests(unittest.TestCase):
    def test_composite_replay_feeds_leaderboard_gaps_and_validity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "acc_bc.rec"
            write_composite_race(rec)
            self.assertEqual(RecordingReader(rec).read_header().transport, "composite")
            conn = connect_db(Path(tmp) / "t.db")
            apply_migrations(conn)
            try:
                buf = ReplayBuffer(rec, speed=0.0)
                Sampler(
                    buffer=buf,
                    decoder=default_registry().get("acc").decoder(composite=True),
                    conn=conn,
                    clock=lambda: buf.last_timestamp_s,
                ).run_replay()
                end = buf.last_timestamp_s

                laps = conn.execute(
                    "SELECT lap_number, driver_car_index, is_valid FROM laps ORDER BY lap_number"
                ).fetchall()
                self.assertEqual([tuple(r) for r in laps], [(1, PLAYER, 1), (2, PLAYER, 0), (3, PLAYER, 1)])

                with LocalHarness.from_db(conn, clock=lambda: end, stale_threshold_s=1e9) as h:
                    names = {t["name"] for t in h.list_tools()}
                    self.assertIn("get_leaderboard", names)
                    self.assertIn("get_gap_to", names)
                    board = h.call("get_leaderboard", {})
                    self.assertTrue(board.available, board.reason)
                    text = json.dumps(board.data)
                    self.assertIn("Ana Silva", text)
                    ahead = h.call("get_gap_to", {"target": "ahead"})
                    self.assertTrue(ahead.available, ahead.reason)
                    self.assertIn("2.0", json.dumps(ahead.data))
                    behind = h.call("get_gap_to", {"target": "behind"})
                    self.assertTrue(behind.available, behind.reason)
                    self.assertIn("5.0", json.dumps(behind.data))
            finally:
                conn.close()

    def test_shm_only_recording_still_degrades(self) -> None:
        caps = default_registry().get("acc").decoder(composite=False).capabilities()
        self.assertEqual(caps["standings.entries"], Provenance.UNAVAILABLE)


class RecorderTests(unittest.TestCase):
    def test_record_shm_with_broadcast_writes_composite_file(self) -> None:
        from racing.devtools.record import record_shm

        sock = FakeSocket()
        broadcast = AccBroadcastBuffer(socket_factory=lambda: sock, start_thread=False)
        datagrams = iter(
            [
                srv.encode_registration_result(bc.RegistrationResult(1, True, False, "")),
                realtime(),
                car_update(PLAYER, position=1, laps=0, spline=0.1),
                srv.encode_broadcast_event(bc.BroadcastEvent(5, "", 0, PLAYER)),
            ]
        )
        blocks = {"graphics": graphics_with_player(packet_id=1), "static": acc_static()}

        def reader(name: str) -> bytes | None:
            data = next(datagrams, None)
            if data is not None:
                broadcast.handle_datagram(data)  # as the listener thread would
            return blocks.get(name)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "acc.rec"
            record_shm(
                blocks={"graphics": ShmBlockSpec("graphics", 0), "static": ShmBlockSpec("static", 0)},
                output_path=out,
                game_id="acc",
                hz=200.0,
                duration_s=0.05,
                reader=reader,
                broadcast=broadcast,
            )
            rd = RecordingReader(out)
            self.assertEqual(rd.read_header().transport, "composite")
            _header, records = rd.read_all()
            channels = {r.channel for r in records}
            self.assertTrue({"graphics", "static", "udp.realtime", f"udp.car.{PLAYER}", "udp.event"} <= channels)
            seqs = [r.seq for r in records]
            self.assertEqual(len(seqs), len(set(seqs)))
        self.assertEqual(sock.sent[-1], bc.encode_unregister(1))  # closed at the end


# ---------------------------------------------------------------------------- race-start clip


class RaceStartClipTests(unittest.TestCase):
    def event(self, **payload) -> EventRecord:
        return EventRecord(id=1, session_id=1, type="green_flag", priority=2, lap=1, created_at=0.0, payload=payload)

    def test_clip_key_and_fallback(self) -> None:
        import wave

        from racing.app.agent.audio.callouts import CalloutLibrary, clip_key

        self.assertEqual(clip_key(self.event(race_start=True)), "race_start")
        self.assertEqual(clip_key(self.event(restart=True)), "race_start")  # a restart is "race is on" too

        def write_wav(path: Path, value: int) -> None:
            with wave.open(str(path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(value.to_bytes(2, "little", signed=True) * 240)

        with tempfile.TemporaryDirectory() as tmp:
            write_wav(Path(tmp) / "green_flag.wav", 100)
            lib = CalloutLibrary(callouts_dir=tmp)
            green = lib.get_clip("green_flag")
            self.assertEqual(lib.clip_for_event(self.event(race_start=True)).pcm_bytes, green.pcm_bytes)
            write_wav(Path(tmp) / "race_start.wav", 200)
            lib = CalloutLibrary(callouts_dir=tmp)
            start = lib.clip_for_event(self.event(race_start=True))
            self.assertNotEqual(start.pcm_bytes, green.pcm_bytes)
            self.assertIn("We're racing", lib.describe_event(self.event(race_start=True)))


if __name__ == "__main__":
    unittest.main()
