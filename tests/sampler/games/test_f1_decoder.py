"""F1 25/26 decoding: specs, capabilities, sanity checks and native events."""

from __future__ import annotations

import json
import struct
import tempfile
import unittest
from pathlib import Path

from racing.common.canonical import (
    FlagType,
    Provenance,
    SafetyCarStatus,
    SessionType,
)
from racing.common.db import apply_migrations, connect_db
from racing.devtools.inspect_db import inspect_database
from racing.sampler.buffers.base import RawEvent, RawSlot, RawSnapshot
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.context import ContextTracker
from racing.sampler.games.f1.auto import (
    F1_25_SPEC,
    F1_26_SPEC,
    classify_f1_packet,
    parse_f1_header,
)
from racing.sampler.registry import default_registry
from racing.sampler.sampler import Sampler
from racing.sampler.sinks.base import WriteBatch
from racing.sampler.sinks.events import EventSink
from tests.support.f1_packets import F1_25_PACKETS, F1_26_PACKETS, sample_f1_packets


class F1DecoderTests(unittest.TestCase):
    def test_f1_decoder_capabilities_and_incremental_decode(self) -> None:
        decoder = F1_25_SPEC.build_decoder()
        caps = decoder.capabilities()
        for field_path in decoder.field_map:
            self.assertEqual(caps[field_path], Provenance.NATIVE)

        pkts = sample_f1_packets(
            lap=3,
            last_lap_ms=84200,
            s1_ms=28000,
            s2_ms=30500,
            speed_kph=312,
            fuel_kg=35.5,
            fl_wear=14.5,
            marshal_zones=[(0.2, 3)],
            safety_car=2,
        )
        slots = {
            ch: RawSlot(channel=ch, data=data, timestamp_s=10.0, seq=idx + 1)
            for idx, (ch, data) in enumerate(pkts.items())
        }
        raw1 = RawSnapshot(
            timestamp_s=10.0,
            slots=slots,
            events=(RawEvent("f1.event", F1_25_PACKETS.pack_event_packet("CHQF"), 10.0, 100),),
        )
        frame1 = decoder.decode(raw1)

        self.assertEqual(frame1.session.track_name, "Monza")
        self.assertEqual(frame1.session.session_type, SessionType.RACE)
        self.assertEqual(frame1.own_car.speed_kph, 312.0)
        self.assertEqual(frame1.own_car.current_lap, 3)
        self.assertEqual(frame1.tyres.visual_compound, "soft")
        self.assertAlmostEqual(frame1.tyres.fl.wear_pct, 14.5, places=3)
        self.assertEqual(frame1.tyres.fl.surface_temp_c, 95.0)
        self.assertEqual(frame1.flags.flag, FlagType.YELLOW)
        self.assertEqual(frame1.flags.safety_car, SafetyCarStatus.VIRTUAL)
        self.assertEqual(len(frame1.standings.entries), 2)
        self.assertEqual(frame1.standings.entries[0].driver_name, "Leclerc")
        self.assertEqual([e.code for e in frame1.native_events], ["chequered_flag"])

        # Capability contract: every declared NATIVE field is populated when all channels are present
        for field_path, prov in caps.items():
            if prov == Provenance.NATIVE:
                obj = frame1
                for part in field_path.split("."):
                    obj = getattr(obj, part)
                self.assertIsNotNone(obj, f"Native field {field_path} was None")

        # Incremental decode: reuse unchanged sequences, only update modified telemetry slot
        pkts_next = sample_f1_packets(speed_kph=325)
        slots2 = dict(slots)
        slots2["f1.car_telemetry"] = RawSlot(
            channel="f1.car_telemetry",
            data=pkts_next["f1.car_telemetry"],
            timestamp_s=10.5,
            seq=99,
        )
        frame2 = decoder.decode(RawSnapshot(timestamp_s=10.5, slots=slots2, events=()))
        self.assertEqual(frame2.own_car.speed_kph, 325.0)
        self.assertEqual(frame2.freshness["own_car"], 10.5)
        self.assertEqual(frame2.freshness["weather"], 10.0)
        self.assertEqual(frame2.native_events, [])

    def test_decoder_sanity_checks(self) -> None:
        decoder = F1_25_SPEC.build_decoder()
        pkts1 = sample_f1_packets(session_uid=555, lap=5, fuel_kg=25.0, in_pits=False, speed_kph=280)
        slots1 = {
            ch: RawSlot(ch, data, 1.0, idx + 1)
            for idx, (ch, data) in enumerate(pkts1.items())
        }
        frame1 = decoder.decode(RawSnapshot(1.0, slots1))
        self.assertEqual(frame1.own_car.current_lap, 5)
        self.assertAlmostEqual(frame1.fuel.fuel_in_tank_kg, 25.0)

        # Glitch: lap drops to 3, fuel jumps to 40 outside pits, speed out of bounds (900 kph)
        pkts_bad = sample_f1_packets(session_uid=555, lap=3, fuel_kg=40.0, in_pits=False, speed_kph=900)
        slots2 = {
            ch: RawSlot(ch, data, 2.0, idx + 10)
            for idx, (ch, data) in enumerate(pkts_bad.items())
        }
        frame2 = decoder.decode(RawSnapshot(2.0, slots2))
        self.assertEqual(frame2.own_car.current_lap, 5)
        self.assertAlmostEqual(frame2.fuel.fuel_in_tank_kg, 25.0)
        self.assertEqual(frame2.own_car.speed_kph, 280.0)

    def test_f1_25_packet_sizes_match_official_spec(self) -> None:
        pkts = sample_f1_packets()
        self.assertEqual(len(pkts["f1.session"]), 753)
        self.assertEqual(len(pkts["f1.lap_data"]), 1285)
        self.assertEqual(len(pkts["f1.participants"]), 1284)
        self.assertEqual(len(pkts["f1.car_telemetry"]), 1352)
        self.assertEqual(len(pkts["f1.car_status"]), 1239)
        self.assertEqual(len(pkts["f1.car_damage"]), 1041)
        self.assertEqual(len(F1_25_PACKETS.pack_event_packet("CHQF")), 45)
        hdr = parse_f1_header(pkts["f1.session"])
        self.assertEqual(hdr.packet_format, 2025)
        self.assertEqual(hdr.game_year, 25)

    def test_f1_26_spec_extension_24_cars_and_packet_16(self) -> None:
        decoder = F1_26_SPEC.build_decoder()
        self.assertEqual(decoder.game_id, "f1_26")

        pkts_26 = {
            "f1.session": F1_26_PACKETS.pack_session_packet(
                session_uid=202601,
                track_id=42,
                session_type=15,
                active_aero_zones_full=[(0.1, 0.25)],
                drs_zones=[(0.5, 0.7)],
            ),
            "f1.participants": F1_26_PACKETS.pack_participants_packet(
                session_uid=202601,
                player_car_index=23,
                names={0: "Antonelli", 23: "CadillacDriver"},
            ),
            "f1.lap_data": F1_26_PACKETS.pack_lap_data_packet(
                session_uid=202601,
                player_car_index=23,
                cars={
                    0: {"position": 1, "current_lap": 5},
                    23: {"position": 24, "current_lap": 5, "last_lap_ms": 106500},
                },
            ),
            "f1.car_telemetry": F1_26_PACKETS.pack_car_telemetry_packet(
                session_uid=202601,
                player_car_index=23,
                cars={23: {"speed_kph": 334, "gear": 8, "rpm": 12100, "engine_temp_c": 105}},
            ),
            "f1.car_status": F1_26_PACKETS.pack_car_status_packet(
                session_uid=202601,
                player_car_index=23,
                cars={
                    23: {
                        "fuel_in_tank_kg": 41.0,
                        "ers_deploy_mode": 3,
                        "ers_store_energy_j": 3_000_000.0,
                        "ers_harvested_mguk_j": 1_200_000.0,
                        "ers_harvested_mguh_j": 800_000.0,
                        "ers_deployed_this_lap_j": 1_500_000.0,
                        "ers_harvest_limit_per_lap": 9_000_000.0,
                    }
                },
            ),
            "f1.car_damage": F1_26_PACKETS.pack_car_damage_packet(
                session_uid=202601,
                player_car_index=23,
                cars={23: {"fl_wing_damage": 12, "fr_wing_damage": 3}},
            ),
            "f1.car_telemetry_2": F1_26_PACKETS.pack_car_telemetry2_packet(
                session_uid=202601,
                player_car_index=23,
                cars={
                    23: {
                        "active_aero_mode": 1,
                        "active_aero_available": True,
                        "overtake_available": True,
                        "overtake_active": False,
                        "regulations_2026": True,
                    }
                },
            ),
        }

        self.assertEqual(len(pkts_26["f1.session"]), 926)
        self.assertEqual(len(pkts_26["f1.lap_data"]), 1399)
        self.assertEqual(len(pkts_26["f1.participants"]), 1470)
        self.assertEqual(len(pkts_26["f1.car_telemetry"]), 1448)
        self.assertEqual(len(pkts_26["f1.car_status"]), 1445)
        self.assertEqual(len(pkts_26["f1.car_damage"]), 1133)
        self.assertEqual(len(pkts_26["f1.car_telemetry_2"]), 269)
        self.assertEqual(classify_f1_packet(pkts_26["f1.car_telemetry_2"]), ("f1.car_telemetry_2", False))

        slots = {
            ch: RawSlot(ch, data, 5.0, idx + 1)
            for idx, (ch, data) in enumerate(pkts_26.items())
        }
        coll_event = F1_26_PACKETS.pack_event_packet("COLL", details=bytes([23, 0, 2]))
        self.assertEqual(len(coll_event), 45)
        frame = decoder.decode(
            RawSnapshot(
                5.0,
                slots,
                events=(RawEvent("f1.event", coll_event, 5.0, 99),),
            )
        )
        self.assertEqual(frame.session.game_id, "f1_26")
        self.assertEqual(frame.session.track_name, "Madrid")
        self.assertEqual(frame.session.session_type, SessionType.RACE)
        self.assertEqual(frame.own_car.position, 24)
        self.assertEqual(frame.own_car.speed_kph, 334.0)
        self.assertEqual(frame.own_car.ers_deploy_mode, "boost")
        self.assertEqual(frame.own_car.ers_store_energy_j, 3_000_000.0)
        self.assertEqual(frame.own_car.ers_max_store_energy_j, 4_000_000.0)
        self.assertEqual(frame.own_car.ers_harvested_mguk_j, 1_200_000.0)
        self.assertEqual(frame.own_car.ers_harvested_mguh_j, 800_000.0)
        self.assertEqual(frame.own_car.ers_deployed_this_lap_j, 1_500_000.0)
        self.assertEqual(frame.own_car.ers_max_deploy_per_lap_j, 4_000_000.0)
        self.assertEqual(frame.own_car.ers_harvest_limit_per_lap_j, 9_000_000.0)
        self.assertIs(frame.own_car.overtake_available, True)
        self.assertIs(frame.own_car.overtake_active, False)
        self.assertIs(frame.own_car.regulations_2026, True)
        self.assertEqual(frame.session.ruleset, "f1_26")
        self.assertEqual(frame.own_car.wing_damage_fl_pct, 12.0)

        # Also check F1 25 ERS index layout (deployed_this_lap at index 23, no harvest limit)
        f25_dec = F1_25_SPEC.build_decoder()
        f25_frame = f25_dec.decode(
            RawSnapshot(
                6.0,
                {
                    "f1.car_status": RawSlot(
                        "f1.car_status",
                        F1_25_PACKETS.pack_car_status_packet(
                            player_car_index=0,
                            cars={
                                0: {
                                    "ers_store_energy_j": 2_400_000.0,
                                    "ers_deploy_mode": 2,
                                    "ers_harvested_mguk_j": 900_000.0,
                                    "ers_harvested_mguh_j": 500_000.0,
                                    "ers_deployed_this_lap_j": 1_800_000.0,
                                }
                            },
                        ),
                        6.0,
                        1,
                    )
                },
            )
        )
        self.assertEqual(f25_frame.own_car.ers_deploy_mode, "hotlap")
        self.assertEqual(f25_frame.own_car.ers_store_energy_j, 2_400_000.0)
        self.assertEqual(f25_frame.own_car.ers_deployed_this_lap_j, 1_800_000.0)
        self.assertIsNone(f25_frame.own_car.ers_harvest_limit_per_lap_j)
        self.assertEqual(frame.own_car.wing_damage_fr_pct, 3.0)
        self.assertTrue(frame.own_car.drs_allowed)
        self.assertTrue(frame.own_car.drs_active)
        self.assertEqual(frame.standings.player_car_index, 23)
        self.assertEqual(frame.standings.entries[-1].driver_name, "CadillacDriver")
        self.assertEqual(frame.native_events[0].code, "collision")
        self.assertEqual(frame.native_events[0].payload["severity"], 2)

        reg = default_registry()
        self.assertIn("f1_25", reg.list_games())
        self.assertIn("f1_26", reg.list_games())

    def test_f1_26_non_2026_regulations_car(self) -> None:
        decoder = F1_26_SPEC.build_decoder()
        slots = {
            "f1.session": RawSlot(
                "f1.session",
                F1_26_PACKETS.pack_session_packet(session_uid=202602, track_id=11, session_type=15),
                1.0,
                1,
            ),
            "f1.car_telemetry": RawSlot(
                "f1.car_telemetry",
                F1_26_PACKETS.pack_car_telemetry_packet(
                    session_uid=202602,
                    player_car_index=0,
                    cars={0: {"speed_kph": 310, "gear": 8, "drs_active": True}},
                ),
                1.0,
                1,
            ),
            "f1.car_status": RawSlot(
                "f1.car_status",
                F1_26_PACKETS.pack_car_status_packet(
                    session_uid=202602,
                    player_car_index=0,
                    cars={
                        0: {
                            "drs_allowed": True,
                            "ers_deploy_mode": 3,
                            "ers_store_energy_j": 2_500_000.0,
                            "ers_harvest_limit_per_lap": 8_500_000.0,
                        }
                    },
                ),
                1.0,
                1,
            ),
            "f1.car_telemetry_2": RawSlot(
                "f1.car_telemetry_2",
                F1_26_PACKETS.pack_car_telemetry2_packet(
                    session_uid=202602,
                    player_car_index=0,
                    cars={
                        0: {
                            "active_aero_mode": 0,
                            "active_aero_available": False,
                            "overtake_available": True,
                            "overtake_active": True,
                            "regulations_2026": False,
                        }
                    },
                ),
                1.0,
                1,
            ),
        }
        frame1 = decoder.decode(RawSnapshot(1.0, slots))
        self.assertIs(frame1.own_car.regulations_2026, False)
        self.assertEqual(frame1.session.ruleset, "f1_25")
        self.assertIs(frame1.own_car.drs_allowed, True)
        self.assertIs(frame1.own_car.drs_active, True)
        self.assertEqual(frame1.own_car.ers_deploy_mode, "overtake")
        self.assertIsNone(frame1.own_car.ers_harvest_limit_per_lap_j)
        self.assertIsNone(frame1.own_car.overtake_available)
        self.assertIsNone(frame1.own_car.overtake_active)

        # Subsequent tick where ONLY f1.car_status updates (f1.car_telemetry_2 stays unchanged)
        slots_tick2 = {
            **slots,
            "f1.car_status": RawSlot(
                "f1.car_status",
                F1_26_PACKETS.pack_car_status_packet(
                    session_uid=202602,
                    player_car_index=0,
                    cars={
                        0: {
                            "drs_allowed": True,
                            "ers_deploy_mode": 3,
                            "ers_store_energy_j": 2_200_000.0,
                            "ers_harvest_limit_per_lap": 9_000_000.0,
                        }
                    },
                ),
                2.0,
                2,
            ),
        }
        frame2 = decoder.decode(RawSnapshot(2.0, slots_tick2))
        self.assertIs(frame2.own_car.regulations_2026, False)
        self.assertEqual(frame2.own_car.ers_deploy_mode, "overtake")
        self.assertIsNone(frame2.own_car.ers_harvest_limit_per_lap_j)
        self.assertIsNone(frame2.own_car.overtake_available)
        self.assertIsNone(frame2.own_car.overtake_active)

    def test_pdf_session_types_tracks_events_and_result_status_filter(self) -> None:
        import struct

        dec25 = F1_25_SPEC.build_decoder()
        for st_id, expected in (
            (1, SessionType.PRACTICE),
            (10, SessionType.QUALIFYING),
            (14, SessionType.QUALIFYING),
            (15, SessionType.RACE),
            (17, SessionType.RACE),
            (18, SessionType.UNKNOWN),
        ):
            raw = RawSnapshot(
                1.0,
                {
                    "f1.session": RawSlot(
                        "f1.session",
                        F1_25_PACKETS.pack_session_packet(session_type=st_id, track_id=39),
                        1.0,
                        st_id,
                    )
                },
            )
            f = dec25.decode(raw)
            self.assertEqual(f.session.session_type, expected)
            self.assertEqual(f.session.track_name, "Silverstone (Reverse)")

        # Inactive (1) and invalid (0) cars filtered from standings
        lap_pkt = F1_25_PACKETS.pack_lap_data_packet(
            cars={
                0: {"position": 1, "current_lap": 2, "result_status": 2},
                1: {"position": 2, "current_lap": 2, "result_status": 1},
                2: {"position": 3, "current_lap": 2, "result_status": 0},
            }
        )
        part_pkt = F1_25_PACKETS.pack_participants_packet(names={0: "Active", 1: "Inactive", 2: "Invalid"})
        f_stand = dec25.decode(
            RawSnapshot(
                2.0,
                {
                    "f1.lap_data": RawSlot("f1.lap_data", lap_pkt, 2.0, 100),
                    "f1.participants": RawSlot("f1.participants", part_pkt, 2.0, 101),
                },
            )
        )
        self.assertEqual([e.driver_name for e in f_stand.standings.entries], ["Active"])

        # F1 25 DRSD and SGSV event payloads
        drsd_pkt = F1_25_PACKETS.pack_event_packet("DRSD", details=bytes([1]))
        sgsv_pkt = F1_25_PACKETS.pack_event_packet("SGSV", details=struct.pack("<Bf", 4, 5.25))
        f_ev25 = dec25.decode(
            RawSnapshot(
                3.0,
                {},
                events=(
                    RawEvent("f1.event", drsd_pkt, 3.0, 1),
                    RawEvent("f1.event", sgsv_pkt, 3.1, 2),
                ),
            )
        )
        self.assertEqual(f_ev25.native_events[0].payload, {"reason": 1})
        self.assertEqual(f_ev25.native_events[1].payload, {"vehicle_index": 4, "stop_time_s": 5.25, "is_player": False})

        # F1 26 PMEN, PMDI, OVEN, OVDI events and EventSink mapping
        dec26 = F1_26_SPEC.build_decoder()
        f_ev26 = dec26.decode(
            RawSnapshot(
                4.0,
                {},
                events=(
                    RawEvent("f1.event", F1_26_PACKETS.pack_event_packet("PMEN", details=bytes([2])), 4.0, 1),
                    RawEvent("f1.event", F1_26_PACKETS.pack_event_packet("PMDI"), 4.1, 2),
                    RawEvent("f1.event", F1_26_PACKETS.pack_event_packet("OVEN"), 4.2, 3),
                    RawEvent("f1.event", F1_26_PACKETS.pack_event_packet("OVDI"), 4.3, 4),
                ),
            )
        )
        self.assertEqual(f_ev26.native_events[0].payload, {"reason": 2})
        self.assertEqual([e.code for e in f_ev26.native_events], ["partial_straight_mode_started", "partial_straight_mode_ended", "overtake_mode_enabled", "overtake_mode_disabled"])

        # Check EventSink converts PMEN/OVEN/OVDI to drs_state_changed rows
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events26.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            with conn:
                sid = conn.execute(
                    "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                    "VALUES ('u', 'f1_26', 'Madrid', 'race', 0.0, '{}')"
                ).lastrowid
            ctx = ContextTracker().update(f_ev26, session_id=sid)
            batch = WriteBatch()
            EventSink().on_frame(f_ev26, ctx, batch)
            batch.commit(conn)
            rows = conn.execute("SELECT type, payload FROM events ORDER BY id").fetchall()
            conn.close()
            self.assertEqual([r["type"] for r in rows], ["drs_state_changed"] * 4)
            self.assertEqual(json.loads(rows[0]["payload"]), {"enabled": False, "native_code": "partial_straight_mode_started", "reason": 2})
            self.assertEqual(json.loads(rows[2]["payload"]), {"enabled": True, "native_code": "overtake_mode_enabled"})

    def test_f1_brake_temps_and_car_settings_decoded(self) -> None:
        for spec, packets in ((F1_25_SPEC, F1_25_PACKETS), (F1_26_SPEC, F1_26_PACKETS)):
            decoder = spec.build_decoder()
            telem = packets.pack_car_telemetry_packet(cars={0: {"brake_temps": (310, 320, 510, 520)}})
            status = packets.pack_car_status_packet(
                cars={0: {"traction_control": 2, "anti_lock_brakes": 1, "fuel_mix": 3, "front_brake_bias": 57}}
            )
            frame = decoder.decode(
                RawSnapshot(
                    1.0,
                    {
                        "f1.car_telemetry": RawSlot("f1.car_telemetry", telem, 1.0, 1),
                        "f1.car_status": RawSlot("f1.car_status", status, 1.0, 2),
                    },
                )
            )
            t = frame.tyres
            self.assertEqual(
                (t.rl.brake_temp_c, t.rr.brake_temp_c, t.fl.brake_temp_c, t.fr.brake_temp_c),
                (310.0, 320.0, 510.0, 520.0),
            )
            car = frame.own_car
            self.assertEqual((car.tc_level, car.abs_level, car.engine_map, car.brake_bias_pct), (2, 1, "max", 57.0))
            caps = decoder.capabilities()
            self.assertEqual(caps["tyres.fl.brake_pad_mm"], Provenance.UNAVAILABLE)
            self.assertEqual(caps["own_car.mandatory_pit_done"], Provenance.UNAVAILABLE)
            self.assertEqual(caps["weather.track_grip"], Provenance.UNAVAILABLE)

    def test_f1_decodes_flbk_event_details(self) -> None:
        raw_evt = RawEvent(
            channel="f1.event",
            data=F1_26_PACKETS.pack_event_packet("FLBK", struct.pack("<If", 1234, 56.75)),
            timestamp_s=12.0,
            seq=1,
        )
        decoded = F1_26_SPEC.decode_event(raw_evt)
        self.assertIsNotNone(decoded)
        assert decoded is not None
        self.assertEqual(decoded.code, "flashback")
        self.assertEqual(decoded.payload["flashback_frame_identifier"], 1234)
        self.assertAlmostEqual(decoded.payload["flashback_session_time_s"], 56.75, places=5)

    def test_f1_game_alias_auto_detects_25_and_26_and_auto_removed(self) -> None:
        reg = default_registry()
        with self.assertRaises(KeyError):
            reg.get("auto")

        decoder = reg.get("f1").build_decoder()
        self.assertEqual(decoder.game_id, "f1")

        # Decode F1 25 packets -> switches dynamically to f1_25
        pkts_25 = sample_f1_packets(session_uid=202501, lap=2, speed_kph=275)
        slots_25 = {
            ch: RawSlot(ch, payload, 1.0, idx + 1)
            for idx, (ch, payload) in enumerate(pkts_25.items())
        }
        frame25 = decoder.decode(RawSnapshot(1.0, slots_25))
        self.assertEqual(decoder.game_id, "f1_25")
        self.assertIsNotNone(frame25.session)
        assert frame25.session is not None
        self.assertEqual(frame25.session.game_id, "f1_25")
        self.assertEqual(frame25.own_car.speed_kph, 275.0)

        # Simulate F1 25 2026 Season Pack (packet_format=2026, game_year=25) mixed with stale 2025 slots
        def with_game_year_25(payload: bytes) -> bytes:
            buf = bytearray(payload)
            buf[2] = 25
            return bytes(buf)

        pkts_26 = {
            "f1.session": with_game_year_25(
                F1_26_PACKETS.pack_session_packet(session_uid=202699, track_id=42, session_type=15)
            ),
            "f1.lap_data": with_game_year_25(
                F1_26_PACKETS.pack_lap_data_packet(
                    session_uid=202699,
                    player_car_index=0,
                    cars={0: {"position": 1, "current_lap": 3}},
                )
            ),
            "f1.car_telemetry": with_game_year_25(
                F1_26_PACKETS.pack_car_telemetry_packet(
                    session_uid=202699,
                    player_car_index=0,
                    cars={0: {"speed_kph": 334, "gear": 8, "rpm": 12000}},
                )
            ),
            "f1.car_telemetry_2": with_game_year_25(
                F1_26_PACKETS.pack_car_telemetry2_packet(
                    session_uid=202699,
                    player_car_index=0,
                    cars={0: {"regulations_2026": True, "overtake_available": True}},
                )
            ),
        }
        mixed_slots = dict(slots_25)
        for idx, (ch, payload) in enumerate(pkts_26.items()):
            mixed_slots[ch] = RawSlot(ch, payload, 2.0, 20 + idx)

        frame26 = decoder.decode(RawSnapshot(2.0, mixed_slots))
        self.assertEqual(decoder.game_id, "f1_26")
        self.assertIsNotNone(frame26.session)
        assert frame26.session is not None
        self.assertEqual(frame26.session.game_id, "f1_26")
        self.assertEqual(frame26.session.track_name, "Madrid")
        self.assertEqual(frame26.own_car.speed_kph, 334.0)

        # End-to-end Sampler using profile 'f1' persists resolved game_id ('f1_26') in sessions & heartbeat
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "f1_alias.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                for payload in pkts_26.values():
                    buf.ingest_datagram(payload, timestamp_s=1700000500.0)
                sampler = Sampler(
                    buffer=buf,
                    decoder=reg.get("f1").build_decoder(),
                    conn=conn,
                    clock=lambda: 1700000500.0,
                )
                sampler.tick()
            finally:
                buf.close()
                conn.close()

            summary = inspect_database(db_path)
            self.assertEqual(len(summary["sessions"]), 1)
            self.assertEqual(summary["sessions"][0]["game_id"], "f1_26")
            self.assertIsNotNone(summary["heartbeat"])
            self.assertEqual(summary["heartbeat"]["game_id"], "f1_26")

    def test_f1_pena_decoder_tags_is_player_without_dropping_ai_penalties(self) -> None:
        details = bytes([0, 41, 4, 255, 5, 9, 0])  # vehicle_index=4
        raw_ai = RawEvent(
            channel="f1.event",
            data=F1_25_PACKETS.pack_event_packet("PENA", details=details, player_car_index=0),
            timestamp_s=10.0,
            seq=1,
        )
        ev_ai = F1_25_SPEC.decode_event(raw_ai)
        self.assertIsNotNone(ev_ai)
        assert ev_ai is not None
        self.assertEqual(ev_ai.payload["vehicle_index"], 4)
        self.assertIs(ev_ai.payload["is_player"], False)

        raw_player = RawEvent(
            channel="f1.event",
            data=F1_25_PACKETS.pack_event_packet("PENA", details=details, player_car_index=4),
            timestamp_s=11.0,
            seq=2,
        )
        ev_player = F1_25_SPEC.decode_event(raw_player)
        self.assertIsNotNone(ev_player)
        assert ev_player is not None
        self.assertIs(ev_player.payload["is_player"], True)
