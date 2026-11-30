"""Phase 1 unit and integration tests: F1 UDP decoder, sinks, rules, Sampler, and inspect_db."""

from __future__ import annotations

import contextlib
import io
import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from racing.app.harness.repositories.agent_state import SqliteAgentStateRepository
from racing.common.canonical import (
    CanonicalFrame,
    DriverStanding,
    FlagsState,
    FlagType,
    FuelState,
    NativeCode,
    NativeEvent,
    OwnCarState,
    Provenance,
    RewindInfo,
    SafetyCarStatus,
    SessionState,
    SessionType,
    StandingsState,
    TyreCorner,
    TyresState,
)
from racing.common.db import apply_migrations, connect_db
from racing.devtools.inspect_db import inspect_database
from racing.devtools.inspect_db import main as inspect_db_cli
from racing.devtools.record import record_udp
from racing.sampler.buffers.base import RawEvent, RawSlot, RawSnapshot
from racing.sampler.buffers.replay import RecordingReader, RecordingWriter, RecordType, ReplayBuffer
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.context import ContextTracker
from racing.sampler.games.f1.auto import (
    F1_25_SPEC,
    F1_26_SPEC,
    F1_HEADER_STRUCT,
    classify_f1_packet,
    parse_f1_header,
)
from racing.sampler.main import main as sampler_cli
from racing.sampler.registry import default_registry
from racing.sampler.rules.base import EmittedEvent
from racing.sampler.rules.flags import FlagRule
from racing.sampler.rules.fuel import FuelRule
from racing.sampler.rules.laps import LapRule
from racing.sampler.rules.pit import PitRule
from racing.sampler.rules.position import PositionRule
from racing.sampler.sampler import Sampler
from racing.sampler.sinks.base import Sink, WriteBatch
from racing.sampler.sinks.current_state import CurrentStateSink
from racing.sampler.sinks.events import EventSink
from racing.sampler.sinks.laps import LapSink
from racing.sampler.sinks.samples import SampleSink
from tests.support.f1_packets import F1_25_PACKETS, F1_26_PACKETS


def _sample_f1_packets(
    *,
    session_uid: int = 999,
    lap: int = 1,
    last_lap_ms: int = 0,
    sector: int = 0,
    s1_ms: int = 0,
    s2_ms: int = 0,
    speed_kph: int = 295,
    fuel_kg: float = 42.0,
    fuel_rem_laps: float = 12.0,
    in_pits: bool = False,
    fia_flag: int = 0,
    marshal_zones: list[tuple[float, int]] | None = None,
    safety_car: int = 0,
    fl_wear: float = 10.0,
) -> dict[str, bytes]:
    pit_status = 2 if in_pits else 0
    return {
        "f1.session": F1_25_PACKETS.pack_session_packet(
            session_uid=session_uid,
            track_id=11,
            session_type=15,
            total_laps=53,
            track_length_m=5793,
            safety_car_status=safety_car,
            marshal_zones=marshal_zones or [(0.1, 0)],
            rain_chance_pct=0,
        ),
        "f1.participants": F1_25_PACKETS.pack_participants_packet(
            session_uid=session_uid,
            names={0: "Leclerc", 1: "Verstappen"},
        ),
        "f1.lap_data": F1_25_PACKETS.pack_lap_data_packet(
            session_uid=session_uid,
            cars={
                0: {
                    "position": 1,
                    "current_lap": lap,
                    "last_lap_ms": last_lap_ms,
                    "sector": sector,
                    "sector1_ms": s1_ms,
                    "sector2_ms": s2_ms,
                    "pit_status": pit_status,
                    "lap_distance_m": 1500.0,
                },
                1: {
                    "position": 2,
                    "current_lap": lap,
                    "gap_ahead_s": 1.4,
                    "gap_leader_s": 1.4,
                    "lap_distance_m": 1400.0,
                },
            },
        ),
        "f1.car_telemetry": F1_25_PACKETS.pack_car_telemetry_packet(
            session_uid=session_uid,
            cars={
                0: {
                    "speed_kph": speed_kph,
                    "gear": 7,
                    "rpm": 11500,
                    "drs_active": True,
                    "surface_temps": (91, 92, 95, 96),
                    "inner_temps": (96, 97, 100, 101),
                    "pressures": (21.5, 21.5, 23.0, 23.0),
                }
            },
        ),
        "f1.car_status": F1_25_PACKETS.pack_car_status_packet(
            session_uid=session_uid,
            cars={
                0: {
                    "fuel_in_tank_kg": fuel_kg,
                    "fuel_capacity_kg": 110.0,
                    "fuel_remaining_laps": fuel_rem_laps,
                    "drs_allowed": True,
                    "actual_compound": 16,
                    "visual_compound": 16,
                    "tyres_age_laps": 4,
                    "fia_flags": fia_flag,
                    "ers_deploy_mode": 2,
                },
                1: {"visual_compound": 17},
            },
        ),
        "f1.car_damage": F1_25_PACKETS.pack_car_damage_packet(
            session_uid=session_uid,
            cars={
                0: {
                    "tyres_wear": (8.0, 8.5, fl_wear, 11.0),
                    "fl_wing_damage": 5,
                    "fr_wing_damage": 0,
                }
            },
        ),
        "f1.motion": F1_25_PACKETS.pack_motion_packet(session_uid=session_uid, cars={0: (512.5, -88.25)}),
    }


class F1DecoderAndUdpTests(unittest.TestCase):
    def test_udp_buffer_slot_swap_and_event_queue(self) -> None:
        buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
        buf.open()
        try:
            pkts = _sample_f1_packets(speed_kph=250)
            buf.ingest_datagram(pkts["f1.car_telemetry"], timestamp_s=1.0)
            pkts2 = _sample_f1_packets(speed_kph=310)
            buf.ingest_datagram(pkts2["f1.car_telemetry"], timestamp_s=1.1)
            buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("DRSE"), timestamp_s=1.2)
            buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("CHQF"), timestamp_s=1.3)

            snap = buf.snapshot()
            self.assertEqual(len(snap.slots), 1)
            self.assertEqual(snap.slots["f1.car_telemetry"].data, pkts2["f1.car_telemetry"])
            self.assertEqual(len(snap.events), 2)
            self.assertEqual(buf.drain_events(), [])
        finally:
            buf.close()

    def test_udp_buffer_live_loopback(self) -> None:
        buf = UdpBuffer(host="127.0.0.1", port=0, classifier=classify_f1_packet, bind_socket=True)
        buf.open()
        try:
            pkts = _sample_f1_packets(speed_kph=288)
            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sender.sendto(pkts["f1.session"], ("127.0.0.1", buf.bound_port))
                sender.sendto(F1_25_PACKETS.pack_event_packet("CHQF"), ("127.0.0.1", buf.bound_port))
            finally:
                sender.close()

            deadline = 0
            snap = buf.snapshot()
            while ("f1.session" not in snap.slots or not snap.events) and deadline < 20:
                import time

                time.sleep(0.02)
                deadline += 1
                next_snap = buf.snapshot()
                if next_snap.events:
                    snap = RawSnapshot(
                        timestamp_s=next_snap.timestamp_s,
                        slots=next_snap.slots,
                        events=snap.events + next_snap.events,
                    )
                else:
                    snap = RawSnapshot(
                        timestamp_s=next_snap.timestamp_s,
                        slots=next_snap.slots,
                        events=snap.events,
                    )
            self.assertIn("f1.session", snap.slots)
            self.assertEqual(len(snap.events), 1)
        finally:
            buf.close()

    def test_f1_decoder_capabilities_and_incremental_decode(self) -> None:
        decoder = F1_25_SPEC.build_decoder()
        caps = decoder.capabilities()
        for field_path in decoder.field_map:
            self.assertEqual(caps[field_path], Provenance.NATIVE)

        pkts = _sample_f1_packets(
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
        pkts_next = _sample_f1_packets(speed_kph=325)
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
        pkts1 = _sample_f1_packets(session_uid=555, lap=5, fuel_kg=25.0, in_pits=False, speed_kph=280)
        slots1 = {
            ch: RawSlot(ch, data, 1.0, idx + 1)
            for idx, (ch, data) in enumerate(pkts1.items())
        }
        frame1 = decoder.decode(RawSnapshot(1.0, slots1))
        self.assertEqual(frame1.own_car.current_lap, 5)
        self.assertAlmostEqual(frame1.fuel.fuel_in_tank_kg, 25.0)

        # Glitch: lap drops to 3, fuel jumps to 40 outside pits, speed out of bounds (900 kph)
        pkts_bad = _sample_f1_packets(session_uid=555, lap=3, fuel_kg=40.0, in_pits=False, speed_kph=900)
        slots2 = {
            ch: RawSlot(ch, data, 2.0, idx + 10)
            for idx, (ch, data) in enumerate(pkts_bad.items())
        }
        frame2 = decoder.decode(RawSnapshot(2.0, slots2))
        self.assertEqual(frame2.own_car.current_lap, 5)
        self.assertAlmostEqual(frame2.fuel.fuel_in_tank_kg, 25.0)
        self.assertEqual(frame2.own_car.speed_kph, 280.0)

    def test_f1_25_packet_sizes_match_official_spec(self) -> None:
        pkts = _sample_f1_packets()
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


class RulesSinksAndSamplerTests(unittest.TestCase):
    def test_flag_rule_debouncing_and_paired_clear(self) -> None:
        decoder = F1_25_SPEC.build_decoder()
        rule = FlagRule(debounce_samples=2, clear_hold_s=0.0)
        tracker = ContextTracker()

        def make_frame(ts: float, seq: int, flag: int) -> object:
            pkts = _sample_f1_packets(lap=2, fia_flag=flag)
            slots = {ch: RawSlot(ch, data, ts, seq + i) for i, (ch, data) in enumerate(pkts.items())}
            return decoder.decode(RawSnapshot(ts, slots))

        # Single yellow glitch -> NO event
        f1 = make_frame(1.0, 10, 3)
        self.assertEqual(rule.observe(f1, tracker.update(f1)), [])
        f2 = make_frame(1.1, 20, 0)
        self.assertEqual(rule.observe(f2, tracker.update(f2)), [])

        # Two consecutive yellow samples -> emits yellow_flag
        f3 = make_frame(1.2, 30, 3)
        self.assertEqual(rule.observe(f3, tracker.update(f3)), [])
        f4 = make_frame(1.3, 40, 3)
        ev_yellow = rule.observe(f4, tracker.update(f4))
        self.assertEqual([e.event_type for e in ev_yellow], ["yellow_flag"])

        # Two consecutive green samples -> emits green_flag and expires yellow_flag
        f5 = make_frame(2.0, 50, 1)
        self.assertEqual(rule.observe(f5, tracker.update(f5)), [])
        f6 = make_frame(2.1, 60, 1)
        ev_green = rule.observe(f6, tracker.update(f6))
        self.assertEqual([e.event_type for e in ev_green], ["green_flag"])
        self.assertEqual(ev_green[0].expire_types, ("yellow_flag",))

    def test_yellow_clears_only_after_hold_and_flicker_is_one_yellow(self) -> None:
        from racing.common.canonical import CanonicalFrame, FlagsState, OwnCarState

        rule = FlagRule(debounce_samples=1, clear_hold_s=3.0)
        tracker = ContextTracker()

        def step(ts: float, flag: FlagType) -> list[str]:
            frame = CanonicalFrame(timestamp_s=ts, own_car=OwnCarState(current_lap=2), flags=FlagsState(flag=flag))
            return [e.event_type for e in rule.observe(frame, tracker.update(frame))]

        got: list[str] = []
        # ACC-style flicker while cars pass a stopped car: yellow, short green gaps, yellow again
        for ts, flag in [(243.8, FlagType.YELLOW), (252.6, FlagType.GREEN), (254.0, FlagType.GREEN),
                         (260.5, FlagType.YELLOW), (262.9, FlagType.GREEN), (264.0, FlagType.GREEN),
                         (266.7, FlagType.YELLOW)]:
            got += step(ts, flag)
        self.assertEqual(got, ["yellow_flag"])
        self.assertEqual(step(268.0, FlagType.GREEN), [])
        self.assertEqual(step(271.1, FlagType.GREEN), ["green_flag"])
        # Blue during an open yellow is announced but does not end the yellow
        self.assertEqual(step(275.0, FlagType.YELLOW), ["yellow_flag"])
        self.assertEqual(step(275.5, FlagType.BLUE), ["blue_flag"])
        self.assertEqual(step(276.0, FlagType.YELLOW), [])
        # Red is never held back behind a yellow
        step(280.0, FlagType.YELLOW)
        self.assertEqual(step(280.5, FlagType.RED), ["red_flag"])

    def test_f1_formation_yellow_is_not_a_hazard_and_lights_out_starts_the_race(self) -> None:
        from racing.sampler.buffers.base import RawEvent

        decoder = F1_25_SPEC.build_decoder()
        rule = FlagRule(debounce_samples=1)
        tracker = ContextTracker()
        seq = [0]

        def step(ts: float, *, events: tuple[str, ...] = (), **packet_kw):
            no_zones = packet_kw.get("marshal_zones") == []
            pkts = _sample_f1_packets(lap=1, **packet_kw)
            if no_zones:  # the helper substitutes a default zone for an empty list
                pkts["f1.session"] = F1_25_PACKETS.pack_session_packet(
                    session_uid=999, track_id=11, session_type=15, total_laps=53, track_length_m=5793,
                    safety_car_status=packet_kw.get("safety_car", 0), marshal_zones=[], rain_chance_pct=0,
                )
            seq[0] += 10
            slots = {ch: RawSlot(ch, d, ts, seq[0] + i) for i, (ch, d) in enumerate(pkts.items())}
            raw_events = tuple(
                RawEvent("f1.event", F1_25_PACKETS.pack_event_packet(code), ts, seq[0] + 9) for code in events
            )
            frame = decoder.decode(RawSnapshot(ts, slots, raw_events))
            return frame, [e for e in rule.observe(frame, tracker.update(frame))]

        # Recorded F1 26 race: LGOT before the formation lap, player FIA flag yellow (3) through
        # the formation lap with all marshal zones green, then start lights and lights out.
        f, evs = step(26.35, events=("LGOT",), fia_flag=3, safety_car=0, marshal_zones=[])
        self.assertNotEqual(f.flags.flag, FlagType.YELLOW)  # no marshal zones yet
        self.assertEqual(evs, [])
        f, evs = step(27.43, fia_flag=3, safety_car=3, marshal_zones=[(0.0, 1), (0.5, 1)])
        self.assertNotEqual(f.flags.flag, FlagType.YELLOW)
        self.assertEqual(evs, [])
        f, evs = step(120.0, fia_flag=3, safety_car=3, marshal_zones=[(0.0, 1), (0.5, 3)])
        self.assertEqual(f.flags.flag, FlagType.YELLOW)  # a real hazard still comes through zones
        step(150.0, fia_flag=3, safety_car=3, marshal_zones=[(0.0, 1), (0.5, 1)])
        step(204.7, fia_flag=0, safety_car=0, marshal_zones=[(0.0, 0)])
        _, evs = step(205.5, events=("STLG",), fia_flag=0, safety_car=0, marshal_zones=[(0.0, 0)])
        self.assertNotIn("green_flag", [e.event_type for e in evs])
        _, evs = step(210.66, events=("LGOT",), fia_flag=0, safety_car=0, marshal_zones=[(0.0, 0)])
        starts = [e for e in evs if e.event_type == "green_flag"]
        self.assertEqual(len(starts), 1)
        self.assertTrue(starts[0].payload["race_start"])
        _, evs = step(260.0, events=("STLG", "LGOT"), fia_flag=0, safety_car=0, marshal_zones=[(0.0, 0)])
        self.assertNotIn("green_flag", [e.event_type for e in evs])  # only one race start

    def test_f1_safety_car_returning_event_latches_safety_car_ending(self) -> None:
        from racing.sampler.buffers.base import RawEvent

        decoder = F1_25_SPEC.build_decoder()
        seq = [0]

        def step(ts: float, safety_car: int, scar: tuple[int, int] | None = None):
            pkts = _sample_f1_packets(lap=5, safety_car=safety_car)
            seq[0] += 10
            slots = {ch: RawSlot(ch, d, ts, seq[0] + i) for i, (ch, d) in enumerate(pkts.items())}
            events = () if scar is None else (
                RawEvent("f1.event", F1_25_PACKETS.pack_event_packet("SCAR", bytes(scar)), ts, seq[0] + 9),
            )
            return decoder.decode(RawSnapshot(ts, slots, events)).flags

        self.assertFalse(step(1.0, 2, (2, 0)).safety_car_ending)  # VSC deployed
        self.assertTrue(step(2.0, 2, (2, 1)).safety_car_ending)  # VSC ending
        self.assertTrue(step(3.0, 2).safety_car_ending)  # stays latched while the VSC is out
        self.assertFalse(step(4.0, 0).safety_car_ending)  # racing again
        self.assertFalse(step(5.0, 1, (1, 0)).safety_car_ending)  # a new safety car does not inherit it
        self.assertFalse(step(6.0, 3, (3, 1)).safety_car_ending)  # the formation lap's car is ignored
        self.assertEqual(decoder.capabilities()["flags.safety_car_ending"], Provenance.NATIVE)

    def test_green_after_formation_is_race_start_and_after_red_is_restart(self) -> None:
        from racing.common.canonical import CanonicalFrame, FlagsState, OwnCarState, SafetyCarStatus

        rule = FlagRule(debounce_samples=1)
        tracker = ContextTracker()

        def step(ts: float, flag: FlagType, sc: SafetyCarStatus = SafetyCarStatus.NONE):
            frame = CanonicalFrame(
                timestamp_s=ts, own_car=OwnCarState(current_lap=1), flags=FlagsState(flag=flag, safety_car=sc)
            )
            return rule.observe(frame, tracker.update(frame))

        self.assertEqual(step(0.0, FlagType.NONE, SafetyCarStatus.FORMATION), [])
        start = step(43.5, FlagType.GREEN)
        self.assertEqual([e.event_type for e in start], ["green_flag"])
        self.assertEqual(start[0].payload, {"cleared": "formation", "race_start": True})
        self.assertEqual(step(60.0, FlagType.NONE), [])
        self.assertEqual(step(61.0, FlagType.GREEN), [])  # later greens without a hazard: silent

        self.assertEqual([e.event_type for e in step(100.0, FlagType.RED)], ["red_flag"])
        restart = step(200.0, FlagType.GREEN)
        self.assertEqual(restart[0].payload, {"cleared": "red", "restart": True})
        self.assertEqual(restart[0].expire_types, ("yellow_flag", "red_flag"))

    def test_f1_blue_flag_from_player_fia_flag_once_per_lap(self) -> None:
        decoder = F1_25_SPEC.build_decoder()
        rule = FlagRule(debounce_samples=2)
        tracker = ContextTracker()
        seq = [0]

        def step(ts: float, lap: int, flag: int, zones: list[tuple[float, int]] | None = None):
            pkts = _sample_f1_packets(lap=lap, fia_flag=flag, marshal_zones=zones)
            seq[0] += 10
            slots = {ch: RawSlot(ch, d, ts, seq[0] + i) for i, (ch, d) in enumerate(pkts.items())}
            frame = decoder.decode(RawSnapshot(ts, slots))
            return [e.event_type for e in rule.observe(frame, tracker.update(frame))], frame

        # A blue marshal zone alone is not a player blue flag.
        _, zone_frame = step(0.5, 2, 0, zones=[(0.0, 2), (0.5, 1)])
        self.assertNotEqual(zone_frame.flags.flag, FlagType.BLUE)

        self.assertEqual(step(1.0, 2, 2)[0], [])
        self.assertEqual(step(1.1, 2, 2)[0], ["blue_flag"])
        # Flicker off and on within the same lap -> no repeat.
        step(1.2, 2, 0), step(1.3, 2, 0)
        self.assertEqual(step(1.4, 2, 2)[0] + step(1.5, 2, 2)[0], [])
        # Next lap announces again.
        step(2.0, 3, 0), step(2.1, 3, 0)
        self.assertEqual(step(2.2, 3, 2)[0] + step(2.3, 3, 2)[0], ["blue_flag"])

    def test_flag_rule_emits_last_lap_black_and_orange(self) -> None:
        from racing.common.canonical import CanonicalFrame, FlagsState, OwnCarState
        from racing.common.events.catalog import EVENT_CATALOG, is_mandatory

        rule = FlagRule(debounce_samples=1)
        tracker = ContextTracker()
        got: list[str] = []
        for i, flag in enumerate([FlagType.WHITE, FlagType.ORANGE, FlagType.BLACK]):
            frame = CanonicalFrame(
                timestamp_s=float(i),
                own_car=OwnCarState(current_lap=5),
                flags=FlagsState(flag=flag),
            )
            got += [e.event_type for e in rule.observe(frame, tracker.update(frame))]
        self.assertEqual(got, ["last_lap", "orange_flag", "black_flag"])
        self.assertTrue(is_mandatory("black_flag"))
        self.assertTrue(EVENT_CATALOG["orange_flag"].critical)
        self.assertFalse(EVENT_CATALOG["blue_flag"].default_subscribed[SessionType.PRACTICE])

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

    def test_fuel_rule_thresholds_with_debounce(self) -> None:
        decoder = F1_25_SPEC.build_decoder()
        rule = FuelRule(
            thresholds_laps=(5.0, 3.0, 2.0, 1.0),
            margin_thresholds_laps=(-0.1, -0.5, -1.0, -2.0),
            debounce_samples=2,
        )
        tracker = ContextTracker()

        def eval_fuel(
            ts: float,
            seq: int,
            rem: float,
            *,
            session_type: int = 15,
            total_laps: int = 53,
            lap: int = 8,
        ) -> list[str]:
            pkts = _sample_f1_packets(lap=lap, fuel_rem_laps=rem)
            pkts["f1.session"] = F1_25_PACKETS.pack_session_packet(
                session_uid=999,
                track_id=11,
                session_type=session_type,
                total_laps=total_laps,
                track_length_m=5793,
            )
            slots = {ch: RawSlot(ch, data, ts, seq + i) for i, (ch, data) in enumerate(pkts.items())}
            f = decoder.decode(RawSnapshot(ts, slots))
            return [e.event_type for e in rule.observe(f, tracker.update(f))]

        # Practice session: m_fuelRemainingLaps represents total tank laps -> crosses 5.0 and 3.0
        self.assertEqual(eval_fuel(1.0, 10, 4.8, session_type=1, total_laps=0), [])
        self.assertEqual(eval_fuel(1.1, 20, 4.7, session_type=1, total_laps=0), ["low_fuel"])
        self.assertEqual(eval_fuel(1.2, 30, 4.6, session_type=1, total_laps=0), [])
        self.assertEqual(eval_fuel(2.0, 40, 2.9, session_type=1, total_laps=0), [])
        self.assertEqual(eval_fuel(2.1, 50, 2.8, session_type=1, total_laps=0), ["low_fuel"])

        # Race session with positive margin (+3.2) on short 5-lap race -> never fires low_fuel even if tank < 5 laps
        rule.reset()
        self.assertEqual(eval_fuel(3.0, 60, 3.2, session_type=15, total_laps=5, lap=4), [])
        self.assertEqual(eval_fuel(3.1, 70, 3.2, session_type=15, total_laps=5, lap=5), [])

        # Race session with negative margin (-0.2, -0.6) -> fires on margin thresholds
        self.assertEqual(eval_fuel(4.0, 80, -0.2, session_type=15, total_laps=53, lap=8), [])
        evs_m1 = eval_fuel(4.1, 90, -0.2, session_type=15, total_laps=53, lap=8)
        self.assertEqual(evs_m1, ["low_fuel"])
        self.assertEqual(eval_fuel(4.2, 100, -0.3, session_type=15, total_laps=53, lap=8), [])
        self.assertEqual(eval_fuel(4.3, 110, -0.6, session_type=15, total_laps=53, lap=8), [])
        self.assertEqual(eval_fuel(4.4, 120, -0.6, session_type=15, total_laps=53, lap=8), ["low_fuel"])

    def test_bad_sink_does_not_halt_sampler_and_replay_to_db_works(self) -> None:
        class FailingSink(Sink):
            def on_frame(self, frame, ctx, batch: WriteBatch) -> None:
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "f1_race.rec"
            db_path = Path(tmp) / "telemetry.db"

            # Build multi-lap recording fixture with yellow->green transition, low fuel, lap transition, and CHQF
            with RecordingWriter(rec_path, game_id="f1", transport="udp", created_at=1700000000.0) as w:
                seq = 0
                steps = [
                    (0.0, dict(lap=1, sector=0, s1_ms=0, s2_ms=0, last_lap_ms=0, fuel_kg=45.0, fuel_rem_laps=0.5, fia_flag=0)),
                    (0.6, dict(lap=1, sector=1, s1_ms=28100, s2_ms=0, last_lap_ms=0, fuel_kg=43.8, fuel_rem_laps=-0.2, fia_flag=3)),
                    (1.2, dict(lap=1, sector=2, s1_ms=28100, s2_ms=31200, last_lap_ms=0, fuel_kg=42.6, fuel_rem_laps=-0.3, fia_flag=3)),
                    (1.8, dict(lap=2, sector=0, s1_ms=0, s2_ms=0, last_lap_ms=85400, fuel_kg=41.5, fuel_rem_laps=-0.4, fia_flag=1)),
                    (2.4, dict(lap=2, sector=1, s1_ms=27900, s2_ms=0, last_lap_ms=85400, fuel_kg=40.3, fuel_rem_laps=-0.6, fia_flag=1)),
                    (3.0, dict(lap=2, sector=2, s1_ms=27900, s2_ms=31100, last_lap_ms=83900, fuel_kg=39.2, fuel_rem_laps=-0.8, fia_flag=1)),
                ]
                for ts, params in steps:
                    pkts = _sample_f1_packets(**params)
                    for ch, payload in pkts.items():
                        seq += 1
                        w.write_slot(ch, payload, ts, seq)
                    if ts == 2.4:
                        seq += 1
                        w.write_event("f1.event", F1_25_PACKETS.pack_event_packet("CHQF"), 2.4, seq)

            conn = connect_db(db_path)
            apply_migrations(conn)
            registry = default_registry()
            profile = registry.get("f1")

            buf = ReplayBuffer(rec_path, speed=0.0)
            sinks = [
                FailingSink(),
                CurrentStateSink(min_interval_s=0.0),
                SampleSink(min_interval_s=0.5),
                LapSink(),
                EventSink(rules=[FlagRule(debounce_samples=2, clear_hold_s=0.0), FuelRule(debounce_samples=2)]),
            ]
            sampler = Sampler(buffer=buf, decoder=profile.build_decoder(), conn=conn, sinks=sinks)

            # Step through each of the 6 ticks (one record per packet + 1 event on tick 5)
            slots = len(_sample_f1_packets())
            with buf:
                for step_idx in range(6):
                    count = slots + 1 if step_idx == 4 else slots
                    buf.step(count)
                    sampler.tick()
            sampler.close(ended_at=3.1)
            conn.close()

            summary = inspect_database(db_path)
            self.assertEqual(len(summary["sessions"]), 1)
            self.assertEqual(summary["sessions"][0]["track"], "Monza")
            self.assertEqual(summary["heartbeat"]["status"], "stopped")
            self.assertEqual(len(summary["current_domains"]), 7)
            self.assertEqual(len(summary["laps"]), 2)
            self.assertEqual(summary["laps"][0]["lap_number"], 1)
            self.assertEqual(summary["laps"][0]["lap_time_ms"], 85400)
            self.assertEqual(summary["laps"][0]["sector1_ms"], 28100)
            self.assertEqual(summary["laps"][0]["sector2_ms"], 31200)
            self.assertEqual(summary["laps"][0]["sector3_ms"], 85400 - 28100 - 31200)
            self.assertGreaterEqual(summary["sample_count"], 4)

            events_by_type = {}
            for ev in summary["events"]:
                events_by_type.setdefault(ev["type"], []).append(ev)
            self.assertIn("yellow_flag", events_by_type)
            self.assertIn("green_flag", events_by_type)
            self.assertIn("low_fuel", events_by_type)
            self.assertIn("race_finished", events_by_type)
            # Yellow flag valid_until was truncated by green_flag at ts=2.4 (or when green triggered)
            yellow_ev = events_by_type["yellow_flag"][0]
            green_ev = events_by_type["green_flag"][0]
            self.assertAlmostEqual(yellow_ev["valid_until"], green_ev["created_at"], places=3)

            self.assertEqual(inspect_db_cli([str(db_path), "--json"]), 0)

            # Verify CLI runner end-to-end against replay fixture into a fresh DB
            cli_db = Path(tmp) / "cli_replay.db"
            cli_cfg = Path(tmp) / "sampler_cli.yaml"
            cli_cfg.write_text(
                f'db:\n  path: "{cli_db.as_posix()}"\nsampler:\n  game_id: f1\n',
                encoding="utf-8",
            )
            with mock.patch("racing.common.config.CONFIG_PATH", cli_cfg):
                self.assertEqual(
                    sampler_cli(["--replay", str(rec_path), "--speed", "0"]),
                    0,
                )
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    sampler_cli(["--config", str(cli_cfg)])
            cli_summary = inspect_database(cli_db)
            self.assertEqual(len(cli_summary["sessions"]), 1)
            self.assertGreaterEqual(len(cli_summary["events"]), 1)

    def test_sampler_restart_resumes_existing_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "resume.db"
            conn = connect_db(db_path)
            apply_migrations(conn)

            # First sampler process runs ticks 1-2 for session_uid=777 and stops cleanly
            buf1 = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf1.open()
            for ch, payload in _sample_f1_packets(session_uid=777, lap=3, speed_kph=280).items():
                buf1.ingest_datagram(payload, timestamp_s=10.0)
            s1 = Sampler(buffer=buf1, decoder=F1_25_SPEC.build_decoder(), conn=conn)
            s1.tick()
            first_id = s1.session_id
            s1.close(ended_at=11.0)
            buf1.close()

            # Second sampler process restarts mid-race with same session_uid=777
            buf2 = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf2.open()
            for ch, payload in _sample_f1_packets(session_uid=777, lap=4, speed_kph=305).items():
                buf2.ingest_datagram(payload, timestamp_s=12.0)
            s2 = Sampler(buffer=buf2, decoder=F1_25_SPEC.build_decoder(), conn=conn)
            s2.tick()
            self.assertEqual(s2.session_id, first_id)
            for ch, payload in _sample_f1_packets(session_uid=777, lap=5, last_lap_ms=83200, speed_kph=310).items():
                buf2.ingest_datagram(payload, timestamp_s=12.5)
            s2.tick()
            buf2.close()

            # Third sampler process receives telemetry before PacketSessionData (NULL placeholder -> merge)
            buf3 = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf3.open()
            pkts3 = _sample_f1_packets(session_uid=777, lap=4, speed_kph=315)
            buf3.ingest_datagram(pkts3["f1.car_telemetry"], timestamp_s=13.0)
            s3 = Sampler(buffer=buf3, decoder=F1_25_SPEC.build_decoder(), conn=conn)
            s3.tick()
            self.assertNotEqual(s3.session_id, first_id)
            # The agent decides about an event while the placeholder is active: that row must move too.
            SqliteAgentStateRepository(conn).add_decision(
                session_id=s3.session_id, event_id=None, event_type="lap_completed", lap=4, created_at=13.2,
                action="drop", reason="duplicate",
            )
            buf3.ingest_datagram(pkts3["f1.session"], timestamp_s=13.5)
            s3.tick()
            self.assertEqual(s3.session_id, first_id)
            self.assertEqual(len(SqliteAgentStateRepository(conn).recent_decisions(first_id)), 1)
            buf3.close()
            conn.close()

            summary = inspect_database(db_path)
            self.assertEqual(len(summary["sessions"]), 1)
            self.assertIsNone(summary["sessions"][0]["ended_at"])
            self.assertEqual(len(summary["laps"]), 1)
            self.assertGreaterEqual(summary["sample_count"], 3)

    def test_udp_buffer_default_clock_is_wall_clock(self) -> None:
        buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
        buf.open()
        try:
            pkts = _sample_f1_packets(session_uid=4242)
            buf.ingest_datagram(pkts["f1.session"])
            snap = buf.snapshot()
            self.assertGreater(snap.timestamp_s, 1_000_000_000.0)
            self.assertGreater(snap.slots["f1.session"].timestamp_s, 1_000_000_000.0)
        finally:
            buf.close()

    def test_idle_sampler_ticks_do_not_create_empty_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "idle.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                now = 1700000123.0
                sampler = Sampler(buffer=buf, decoder=F1_25_SPEC.build_decoder(), conn=conn, clock=lambda: now)
                idle1 = sampler.tick()
                idle2 = sampler.tick()
                self.assertEqual(idle1.timestamp_s, now)
                self.assertEqual(idle2.timestamp_s, now)

                mid_summary = inspect_database(db_path)
                self.assertEqual(mid_summary["sessions"], [])
                self.assertIsNotNone(mid_summary["heartbeat"])
                self.assertEqual(mid_summary["heartbeat"]["status"], "waiting")
                self.assertEqual(mid_summary["heartbeat"]["updated_at"], now)

                now = 1700000124.0
                for payload in _sample_f1_packets(session_uid=555, lap=1).values():
                    buf.ingest_datagram(payload, timestamp_s=now)
                sampler.tick()

                active_summary = inspect_database(db_path)
                self.assertEqual(len(active_summary["sessions"]), 1)
                self.assertEqual(active_summary["sessions"][0]["session_uid"], "555")
                self.assertEqual(active_summary["heartbeat"]["status"], "running")
            finally:
                buf.close()
                conn.close()

    def test_final_lap_recorded_after_chequered_flag_and_cooldown_not_duplicated(self) -> None:
        # Unit check on ContextTracker: no false trigger before CHQF, timer wrap triggers once after CHQF
        tracker = ContextTracker()
        sess = SessionState(game_id="f1", session_uid="999")
        # Before CHQF, even a large timer drop on same lap does not mark final lap complete
        ctx0 = tracker.update(
            CanonicalFrame(
                timestamp_s=1.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=65000, last_lap_time_ms=70717, sector1_time_ms=18100, sector2_time_ms=36100),
            )
        )
        ctx_pre = tracker.update(
            CanonicalFrame(
                timestamp_s=2.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=10, last_lap_time_ms=70717, sector1_time_ms=18100, sector2_time_ms=36100),
            )
        )
        self.assertFalse(ctx0.lap_changed)
        self.assertFalse(ctx_pre.lap_changed)

        # Arm chequered flag ~3s before line, then cross finish line via timer wrap (>5000ms drop)
        ctx_chqf = tracker.update(
            CanonicalFrame(
                timestamp_s=3.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=68000, last_lap_time_ms=70717, sector1_time_ms=18100, sector2_time_ms=36100),
                flags=FlagsState(flag=FlagType.CHEQUERED),
                native_events=[NativeEvent(code=NativeCode.CHEQUERED_FLAG, timestamp_s=3.0)],
            )
        )
        self.assertFalse(ctx_chqf.lap_changed)

        ctx_finish = tracker.update(
            CanonicalFrame(
                timestamp_s=4.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=16, last_lap_time_ms=70717, sector1_time_ms=18100, sector2_time_ms=36100),
            )
        )
        self.assertTrue(ctx_finish.lap_changed)
        self.assertEqual(ctx_finish.completed_lap_number, 5)
        self.assertEqual(ctx_finish.last_sector1_ms, 18100)
        self.assertEqual(ctx_finish.last_sector2_ms, 36100)

        ctx_cooldown = tracker.update(
            CanonicalFrame(
                timestamp_s=5.0,
                session=sess,
                own_car=OwnCarState(current_lap=5, current_lap_time_ms=16, last_lap_time_ms=71095, sector1_time_ms=18100, sector2_time_ms=36100),
            )
        )
        self.assertFalse(ctx_cooldown.lap_changed)

        # End-to-end Sampler + LapSink test when last_lap_time_ms updates at finish line after CHQF
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "final_lap.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                ts_now = 1700000200.0
                sampler = Sampler(buffer=buf, decoder=F1_25_SPEC.build_decoder(), conn=conn, clock=lambda: ts_now)

                steps = [
                    (1700000200.0, dict(session_uid=888, lap=4, sector=2, s1_ms=17900, s2_ms=35800, last_lap_ms=0), False),
                    (1700000201.0, dict(session_uid=888, lap=5, sector=1, s1_ms=18102, s2_ms=0, last_lap_ms=70717), False),
                    (1700000202.0, dict(session_uid=888, lap=5, sector=2, s1_ms=18102, s2_ms=36163, last_lap_ms=70717), True),
                    (1700000205.0, dict(session_uid=888, lap=5, sector=2, s1_ms=18102, s2_ms=36163, last_lap_ms=71095), False),
                    (1700000206.0, dict(session_uid=888, lap=5, sector=2, s1_ms=18102, s2_ms=36163, last_lap_ms=71095), False),
                ]
                for idx, (ts, params, send_chqf) in enumerate(steps):
                    ts_now = ts
                    for payload in _sample_f1_packets(**params).values():
                        buf.ingest_datagram(payload, timestamp_s=ts)
                    if send_chqf:
                        buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("CHQF"), timestamp_s=ts)
                    sampler.tick()
                    if idx == 2:
                        # Early CHQF before finish line must not have recorded Lap 5 or released race_finished yet
                        mid_summary = inspect_database(db_path)
                        self.assertEqual(len(mid_summary["laps"]), 1)
                        self.assertNotIn("race_finished", [e["type"] for e in mid_summary["events"]])

                summary = inspect_database(db_path)
                self.assertEqual(len(summary["laps"]), 2)
                fin_evs = [e for e in summary["events"] if e["type"] == "race_finished"]
                self.assertEqual(len(fin_evs), 1)
                self.assertGreaterEqual(fin_evs[0]["created_at"], 1700000205.0)
                self.assertIs(fin_evs[0]["payload"]["player_finished"], True)
                self.assertIn("lap_completed", [e["type"] for e in summary["events"]])
                lap5 = summary["laps"][1]
                self.assertEqual(lap5["lap_number"], 5)
                self.assertEqual(lap5["lap_time_ms"], 71095)
                self.assertEqual(lap5["sector1_ms"], 18102)
                self.assertEqual(lap5["sector2_ms"], 36163)
                self.assertEqual(lap5["sector3_ms"], 71095 - 18102 - 36163)
            finally:
                buf.close()
                conn.close()

    def test_inspect_database_filters_by_session_id_and_cli_prints_session_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "multi_session.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                ts_now = 1700000300.0
                sampler = Sampler(buffer=buf, decoder=F1_25_SPEC.build_decoder(), conn=conn, clock=lambda: ts_now)

                # Session 1
                for ts, lap, last_ms, send_chqf in [
                    (1700000300.0, 1, 0, False),
                    (1700000301.0, 2, 81000, True),
                ]:
                    ts_now = ts
                    for payload in _sample_f1_packets(session_uid=101, lap=lap, last_lap_ms=last_ms).values():
                        buf.ingest_datagram(payload, timestamp_s=ts)
                    if send_chqf:
                        buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("CHQF"), timestamp_s=ts)
                    sampler.tick()
                sid1 = sampler.session_id

                # Session 2
                for ts, lap, last_ms, send_chqf in [
                    (1700000400.0, 1, 0, False),
                    (1700000401.0, 2, 79500, True),
                ]:
                    ts_now = ts
                    for payload in _sample_f1_packets(session_uid=202, lap=lap, last_lap_ms=last_ms).values():
                        buf.ingest_datagram(payload, timestamp_s=ts)
                    if send_chqf:
                        buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("CHQF"), timestamp_s=ts)
                    sampler.tick()
                sid2 = sampler.session_id
            finally:
                buf.close()
                conn.close()

            self.assertIsNotNone(sid1)
            self.assertIsNotNone(sid2)
            self.assertNotEqual(sid1, sid2)

            s2_summary = inspect_database(db_path, session_id=sid2)
            self.assertEqual([s["id"] for s in s2_summary["sessions"]], [sid2])
            self.assertTrue(all(d["session_id"] == sid2 for d in s2_summary["current_domains"]))
            self.assertEqual(len(s2_summary["laps"]), 1)
            self.assertEqual(s2_summary["laps"][0]["session_id"], sid2)
            self.assertEqual(s2_summary["laps"][0]["lap_time_ms"], 79500)
            self.assertGreaterEqual(len(s2_summary["events"]), 1)
            self.assertTrue(all(ev["session_id"] == sid2 for ev in s2_summary["events"]))
            self.assertEqual(s2_summary["sample_count"], 2)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inspect_db_cli([str(db_path), "--session-id", str(sid2)])
            self.assertEqual(rc, 0)
            stdout_text = out.getvalue()
            self.assertIn(f"[session={sid2}] lap=1 time_ms=79500", stdout_text)
            self.assertIn(f"[session={sid2}] race_finished", stdout_text)
            self.assertNotIn(f"[session={sid1}]", stdout_text)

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

    def test_record_udp_auto_classifies_f1_26_packets_and_flbk_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "f1_26_capture.rec"
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe_sock.bind(("127.0.0.1", 0))
            port = probe_sock.getsockname()[1]
            probe_sock.close()

            pkts = _sample_f1_packets(session_uid=9090, lap=2)
            flbk_pkt = F1_26_PACKETS.pack_event_packet("FLBK", struct.pack("<If", 1234, 56.75), session_uid=9090)

            def send_packets() -> None:
                time.sleep(0.05)
                sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sender.sendto(pkts["f1.session"], ("127.0.0.1", port))
                    sender.sendto(pkts["f1.lap_data"], ("127.0.0.1", port))
                    sender.sendto(flbk_pkt, ("127.0.0.1", port))
                finally:
                    sender.close()

            thread = threading.Thread(target=send_packets, daemon=True)
            thread.start()
            count = record_udp(
                port=port,
                output_path=rec_path,
                game_id="f1_26",
                host="127.0.0.1",
                duration_s=2.0,
                max_packets=3,
            )
            thread.join(timeout=2.0)

            self.assertEqual(count, 3)
            header, records = RecordingReader(rec_path).read_all()
            self.assertEqual(header.game_id, "f1_26")
            self.assertEqual([(r.record_type, r.channel) for r in records], [
                (RecordType.SLOT, "f1.session"),
                (RecordType.SLOT, "f1.lap_data"),
                (RecordType.EVENT, "f1.event"),
            ])

    def test_f1_game_alias_auto_detects_25_and_26_and_auto_removed(self) -> None:
        reg = default_registry()
        with self.assertRaises(KeyError):
            reg.get("auto")

        decoder = reg.get("f1").build_decoder()
        self.assertEqual(decoder.game_id, "f1")

        # Decode F1 25 packets -> switches dynamically to f1_25
        pkts_25 = _sample_f1_packets(session_uid=202501, lap=2, speed_kph=275)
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

    def test_rewind_across_lap_boundary_truncates_future_and_rerecords_lap(self) -> None:
        def _patch_hdr(
            payload: bytes,
            *,
            session_time: float,
            frame_identifier: int,
            overall_frame_identifier: int,
        ) -> bytes:
            hdr = parse_f1_header(payload)
            return (
                F1_HEADER_STRUCT.pack(
                    hdr.packet_format,
                    hdr.game_year,
                    hdr.game_major,
                    hdr.game_minor,
                    hdr.packet_version,
                    hdr.packet_id,
                    hdr.session_uid,
                    float(session_time),
                    int(frame_identifier),
                    int(overall_frame_identifier),
                    hdr.player_car_index,
                    hdr.secondary_player_car_index,
                )
                + payload[F1_HEADER_STRUCT.size :]
            )

        def _f1_26_tick_packets(
            *,
            session_uid: int,
            session_time: float,
            frame_id: int,
            overall_id: int,
            lap: int,
            last_lap_ms: int,
            sector: int = 0,
            s1_ms: int = 0,
            s2_ms: int = 0,
            fuel_kg: float = 11.0,
            fuel_rem_laps: float = 6.0,
            fl_wing: int = 0,
        ) -> dict[str, bytes]:
            raw = {
                "f1.session": F1_26_PACKETS.pack_session_packet(
                    session_uid=session_uid,
                    track_id=21,
                    session_type=15,
                    total_laps=5,
                    track_length_m=4909,
                ),
                "f1.lap_data": F1_26_PACKETS.pack_lap_data_packet(
                    session_uid=session_uid,
                    cars={
                        0: {
                            "position": 1,
                            "current_lap": lap,
                            "last_lap_ms": last_lap_ms,
                            "sector": sector,
                            "sector1_ms": s1_ms,
                            "sector2_ms": s2_ms,
                            "lap_distance_m": 2500.0,
                        }
                    },
                ),
                "f1.car_telemetry": F1_26_PACKETS.pack_car_telemetry_packet(
                    session_uid=session_uid,
                    cars={0: {"speed_kph": 280, "gear": 7, "rpm": 11500}},
                ),
                "f1.car_status": F1_26_PACKETS.pack_car_status_packet(
                    session_uid=session_uid,
                    cars={
                        0: {
                            "fuel_in_tank_kg": fuel_kg,
                            "fuel_capacity_kg": 110.0,
                            "fuel_remaining_laps": fuel_rem_laps,
                            "actual_compound": 16,
                            "visual_compound": 16,
                        }
                    },
                ),
                "f1.car_damage": F1_26_PACKETS.pack_car_damage_packet(
                    session_uid=session_uid,
                    cars={0: {"fl_wing_damage": fl_wing, "fr_wing_damage": 0}},
                ),
            }
            return {
                ch: _patch_hdr(
                    payload,
                    session_time=session_time,
                    frame_identifier=frame_id,
                    overall_frame_identifier=overall_id,
                )
                for ch, payload in raw.items()
            }

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rewind.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                now = 1700000600.0
                sampler = Sampler(
                    buffer=buf,
                    decoder=F1_26_SPEC.build_decoder(),
                    conn=conn,
                    sinks=[
                        CurrentStateSink(min_interval_s=0.0),
                        SampleSink(min_interval_s=0.0),
                        LapSink(),
                        EventSink(rules=[FlagRule(debounce_samples=1), FuelRule(debounce_samples=1)]),
                    ],
                    clock=lambda: now,
                )

                # Tick 1: Lap 1 S3
                now = 1700000600.0
                for p in _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=75.0,
                    frame_id=4800,
                    overall_id=4800,
                    lap=1,
                    sector=2,
                    s1_ms=29021,
                    s2_ms=27861,
                    last_lap_ms=0,
                    fuel_kg=11.0,
                    fuel_rem_laps=0.2,
                ).values():
                    buf.ingest_datagram(p, timestamp_s=now)
                sampler.tick()

                # Tick 2: Cross finish line into Lap 2 (abandoned lap time 84708)
                now = 1700000610.0
                for p in _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=84.7,
                    frame_id=5318,
                    overall_id=5318,
                    lap=2,
                    sector=0,
                    last_lap_ms=84708,
                    fuel_kg=10.85,
                    fuel_rem_laps=-0.2,
                ).values():
                    buf.ingest_datagram(p, timestamp_s=now)
                sampler.tick()

                # Tick 3: Front wing damage + PENA event on abandoned Lap 2
                now = 1700000611.0
                for p in _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=85.5,
                    frame_id=5370,
                    overall_id=5370,
                    lap=2,
                    sector=0,
                    last_lap_ms=84708,
                    fuel_kg=10.80,
                    fuel_rem_laps=-0.3,
                    fl_wing=100,
                ).values():
                    buf.ingest_datagram(p, timestamp_s=now)
                pena_pkt = _patch_hdr(
                    F1_26_PACKETS.pack_event_packet(
                        "PENA",
                        struct.pack("<BBBBBBB", 5, 27, 0, 255, 5, 2, 0),
                        session_uid=5555,
                    ),
                    session_time=85.5,
                    frame_identifier=5370,
                    overall_frame_identifier=5370,
                )
                buf.ingest_datagram(pena_pkt, timestamp_s=now)
                sampler.tick()

                pre_summary = inspect_database(db_path)
                self.assertEqual(len(pre_summary["laps"]), 1)
                self.assertEqual(pre_summary["laps"][0]["lap_time_ms"], 84708)
                self.assertTrue(any(ev["type"] == "penalty_issued" for ev in pre_summary["events"]))

                # Tick 4: FLBK event + BUTN countdown event (no slot updates yet)
                now = 1700000612.0
                flbk_pkt = _patch_hdr(
                    F1_26_PACKETS.pack_event_packet(
                        "FLBK",
                        struct.pack("<If", 5032, 79.924),
                        session_uid=5555,
                    ),
                    session_time=85.6,
                    frame_identifier=5376,
                    overall_frame_identifier=5376,
                )
                butn_pkt = _patch_hdr(
                    F1_26_PACKETS.pack_event_packet("BUTN", session_uid=5555),
                    session_time=85.6,
                    frame_identifier=5032,
                    overall_frame_identifier=5376,
                )
                buf.ingest_datagram(flbk_pkt, timestamp_s=now)
                buf.ingest_datagram(butn_pkt, timestamp_s=now)
                sampler.tick()

                # Tick 5: Resumed post-rewind slot burst at st=79.992 (keep telemetry stale to verify stale-slot guard)
                now = 1700000614.0
                rewound_pkts = _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=79.992,
                    frame_id=5032,
                    overall_id=5377,
                    lap=1,
                    sector=2,
                    s1_ms=29021,
                    s2_ms=27861,
                    last_lap_ms=0,
                    fuel_kg=10.99,
                    fuel_rem_laps=0.1,
                    fl_wing=0,
                )
                for ch, p in rewound_pkts.items():
                    if ch != "f1.car_telemetry":
                        buf.ingest_datagram(p, timestamp_s=now)
                rewound_frame = sampler.tick()

                self.assertIsNotNone(rewound_frame.rewind)
                assert rewound_frame.rewind is not None
                self.assertEqual(rewound_frame.rewind.source, "native_event")
                self.assertAlmostEqual(rewound_frame.rewind.to_game_time_s, 79.992, places=3)
                assert rewound_frame.own_car is not None
                self.assertEqual(rewound_frame.own_car.current_lap, 1)
                self.assertEqual(rewound_frame.own_car.wing_damage_fl_pct, 0.0)
                # Stale pre-rewind f1.car_telemetry (ovr=5370 < 5377) was excluded
                self.assertIsNone(rewound_frame.own_car.speed_kph)

                mid_summary = inspect_database(db_path)
                self.assertEqual(mid_summary["laps"], [])
                self.assertFalse(any(ev["type"] == "penalty_issued" for ev in mid_summary["events"]))
                self.assertFalse(any(ev["type"] == "low_fuel" for ev in mid_summary["events"]))
                self.assertTrue(any(ev["type"] == "flashback" for ev in mid_summary["events"]))
                max_sample_gt = conn.execute("SELECT MAX(game_time_s) FROM samples").fetchone()[0]
                self.assertAlmostEqual(max_sample_gt, 79.992, places=3)

                # Tick 6: Drive across finish line again with new Lap 1 time 84463 and re-trigger low_fuel
                now = 1700000619.0
                for p in _f1_26_tick_packets(
                    session_uid=5555,
                    session_time=84.48,
                    frame_id=5291,
                    overall_id=5600,
                    lap=2,
                    sector=0,
                    last_lap_ms=84463,
                    fuel_kg=10.82,
                    fuel_rem_laps=-0.2,
                ).values():
                    buf.ingest_datagram(p, timestamp_s=now)
                sampler.tick()

                end_summary = inspect_database(db_path)
                self.assertEqual(len(end_summary["laps"]), 1)
                lap1 = end_summary["laps"][0]
                self.assertEqual(lap1["lap_number"], 1)
                self.assertEqual(lap1["lap_time_ms"], 84463)
                self.assertEqual(lap1["sector1_ms"], 29021)
                self.assertEqual(lap1["sector2_ms"], 27861)
                self.assertEqual(lap1["sector3_ms"], 84463 - 29021 - 27861)
                self.assertAlmostEqual(lap1["completed_game_time_s"], 84.48, places=2)
                self.assertTrue(any(ev["type"] == "low_fuel" for ev in end_summary["events"]))
                self.assertEqual(len(end_summary["sessions"]), 1)
            finally:
                buf.close()
                conn.close()

    def test_clock_regression_fallback_and_cancelled_rewind_ignored(self) -> None:
        decoder = F1_26_SPEC.build_decoder()

        def _make_slots(st: float, frm: int, ovr: int, lap: int, fuel_kg: float, seq_base: int) -> dict[str, RawSlot]:
            lap_pkt = F1_26_PACKETS.pack_lap_data_packet(session_uid=7070, cars={0: {"position": 1, "current_lap": lap}})
            stat_pkt = F1_26_PACKETS.pack_car_status_packet(
                session_uid=7070,
                cars={0: {"fuel_in_tank_kg": fuel_kg, "fuel_capacity_kg": 110.0, "fuel_remaining_laps": 4.0}},
            )
            sess_pkt = F1_26_PACKETS.pack_session_packet(session_uid=7070, track_id=21, session_type=15)
            out: dict[str, RawSlot] = {}
            for offset, (ch, p) in enumerate([("f1.session", sess_pkt), ("f1.lap_data", lap_pkt), ("f1.car_status", stat_pkt)]):
                hdr = parse_f1_header(p)
                patched = (
                    F1_HEADER_STRUCT.pack(
                        hdr.packet_format,
                        hdr.game_year,
                        hdr.game_major,
                        hdr.game_minor,
                        hdr.packet_version,
                        hdr.packet_id,
                        hdr.session_uid,
                        float(st),
                        int(frm),
                        int(ovr),
                        hdr.player_car_index,
                        hdr.secondary_player_car_index,
                    )
                    + p[F1_HEADER_STRUCT.size :]
                )
                out[ch] = RawSlot(ch, patched, st, seq_base + offset)
            return out

        f1 = decoder.decode(RawSnapshot(1.0, _make_slots(183.161, 10546, 13964, lap=3, fuel_kg=9.8, seq_base=1)))
        self.assertIsNone(f1.rewind)

        # Cancelled rewind jitter (-0.017s) with identical frame_identifier must NOT trigger rewind
        f2 = decoder.decode(RawSnapshot(2.0, _make_slots(183.144, 10546, 13964, lap=3, fuel_kg=9.8, seq_base=10)))
        self.assertIsNone(f2.rewind)

        # Dropped FLBK packet: fallback detects large clock regression + frame drop and bypasses sanity clamps
        f3 = decoder.decode(RawSnapshot(3.0, _make_slots(175.0, 10000, 14000, lap=2, fuel_kg=10.5, seq_base=20)))
        self.assertIsNotNone(f3.rewind)
        assert f3.rewind is not None
        self.assertEqual(f3.rewind.source, "clock_regression")
        self.assertAlmostEqual(f3.rewind.to_game_time_s, 175.0, places=3)
        assert f3.own_car is not None
        assert f3.fuel is not None
        self.assertEqual(f3.own_car.current_lap, 2)
        self.assertAlmostEqual(f3.fuel.fuel_in_tank_kg, 10.5, places=3)

    def test_send_event_sets_ended_at_without_false_rewind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "quit_send.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf.open()
            try:
                now = 1700000700.0
                sampler = Sampler(buffer=buf, decoder=F1_26_SPEC.build_decoder(), conn=conn, clock=lambda: now)
                for ch, payload in _sample_f1_packets(session_uid=6060, lap=2).items():
                    if ch in ("f1.session", "f1.lap_data"):
                        hdr = parse_f1_header(payload)
                        payload = (
                            F1_HEADER_STRUCT.pack(
                                2026,
                                26,
                                hdr.game_major,
                                hdr.game_minor,
                                hdr.packet_version,
                                hdr.packet_id,
                                hdr.session_uid,
                                183.144,
                                10547,
                                13965,
                                hdr.player_car_index,
                                hdr.secondary_player_car_index,
                            )
                            + payload[F1_HEADER_STRUCT.size :]
                        )
                        buf.ingest_datagram(payload, timestamp_s=now)
                sampler.tick()
                self.assertIsNone(inspect_database(db_path)["sessions"][0]["ended_at"])

                now = 1700000705.0
                send_raw = F1_26_PACKETS.pack_event_packet("SEND", session_uid=6060)
                send_hdr = parse_f1_header(send_raw)
                send_patched = (
                    F1_HEADER_STRUCT.pack(
                        send_hdr.packet_format,
                        send_hdr.game_year,
                        send_hdr.game_major,
                        send_hdr.game_minor,
                        send_hdr.packet_version,
                        send_hdr.packet_id,
                        send_hdr.session_uid,
                        183.144,
                        0,
                        0,
                        send_hdr.player_car_index,
                        send_hdr.secondary_player_car_index,
                    )
                    + send_raw[F1_HEADER_STRUCT.size :]
                )
                buf.ingest_datagram(send_patched, timestamp_s=now)
                frame = sampler.tick()
                self.assertIsNone(frame.rewind)

                summary = inspect_database(db_path)
                self.assertEqual(summary["sessions"][0]["ended_at"], now)
            finally:
                buf.close()
                conn.close()

    def test_step_burst_split_tick_guards_and_replay_clock_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "burst_and_clock.rec"
            db_path = Path(tmp) / "burst_and_clock.db"

            # Recording with simultaneous slot bursts + duplicate-channel boundary + SEND
            pkts1 = _sample_f1_packets(session_uid=9191, lap=1, speed_kph=280)
            pkts2 = _sample_f1_packets(session_uid=9191, lap=2, last_lap_ms=82100, speed_kph=300)
            send_pkt = F1_25_PACKETS.pack_event_packet("SEND", session_uid=9191)
            with RecordingWriter(rec_path, game_id="f1", transport="udp", created_at=1700000000.0) as w:
                seq = 0
                for ch, payload in pkts1.items():
                    seq += 1
                    w.write_slot(ch, payload, 10.000, seq)
                # Second frame only 2ms later -> duplicate channel must split into a new burst
                for ch, payload in pkts2.items():
                    seq += 1
                    w.write_slot(ch, payload, 10.002, seq)
                seq += 1
                w.write_event("f1.event", send_pkt, 12.500, seq)

            with ReplayBuffer(rec_path, speed=0.0) as buf:
                self.assertEqual(buf.step_burst(), len(pkts1))
                self.assertAlmostEqual(buf.last_timestamp_s, 10.000, places=3)
                self.assertEqual(buf.step_burst(), len(pkts2))
                self.assertAlmostEqual(buf.last_timestamp_s, 10.002, places=3)
                self.assertEqual(buf.step_burst(), 1)
                self.assertAlmostEqual(buf.last_timestamp_s, 12.500, places=3)
                self.assertTrue(buf.finished)

            # CLI --replay uses consistent recording timestamps for started_at, ended_at, heartbeat
            cfg_path = Path(tmp) / "replay_cfg.yaml"
            cfg_path.write_text(
                f'db:\n  path: "{db_path.as_posix()}"\nsampler:\n  game_id: f1\n',
                encoding="utf-8",
            )
            with mock.patch("racing.common.config.CONFIG_PATH", cfg_path):
                rc = sampler_cli(["--replay", str(rec_path), "--speed", "0"])
            self.assertEqual(rc, 0)
            summary = inspect_database(db_path)
            sess = summary["sessions"][0]
            self.assertAlmostEqual(sess["started_at"], 10.000, places=3)
            self.assertAlmostEqual(sess["ended_at"], 12.500, places=3)
            self.assertAlmostEqual(summary["heartbeat"]["updated_at"], 12.500, places=3)

            # Live split-burst guard: SampleSink skips own_car=None, EventSink backfills flashback.lap
            split_db = Path(tmp) / "split.db"
            conn = connect_db(split_db)
            apply_migrations(conn)
            buf2 = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
            buf2.open()
            try:
                now = 1700000900.0
                sampler = Sampler(buffer=buf2, decoder=F1_26_SPEC.build_decoder(), conn=conn, clock=lambda: now)

                def _hdr(p: bytes, st: float, frm: int, ovr: int) -> bytes:
                    h = parse_f1_header(p)
                    return (
                        F1_HEADER_STRUCT.pack(
                            h.packet_format, h.game_year, h.game_major, h.game_minor,
                            h.packet_version, h.packet_id, h.session_uid,
                            float(st), int(frm), int(ovr),
                            h.player_car_index, h.secondary_player_car_index,
                        )
                        + p[F1_HEADER_STRUCT.size :]
                    )

                # Initial full frame on Lap 2 at st=100.0
                for p in (
                    F1_26_PACKETS.pack_session_packet(session_uid=9292, track_id=21, session_type=15),
                    F1_26_PACKETS.pack_lap_data_packet(session_uid=9292, cars={0: {"position": 1, "current_lap": 2}}),
                ):
                    buf2.ingest_datagram(_hdr(p, 100.0, 5000, 5000), timestamp_s=now)
                sampler.tick()

                # Rewind tick receives ONLY f1.session first (own_car is None)
                now = 1700000901.0
                buf2.ingest_datagram(
                    _hdr(F1_26_PACKETS.pack_session_packet(session_uid=9292, track_id=21, session_type=15), 90.0, 4500, 5001),
                    timestamp_s=now,
                )
                sampler.tick()
                null_samples = conn.execute("SELECT COUNT(*) FROM samples WHERE lap_number IS NULL").fetchone()[0]
                self.assertEqual(null_samples, 0)

                # Next tick (1ms later) delivers f1.lap_data -> full sample written + flashback.lap backfilled
                now = 1700000901.001
                buf2.ingest_datagram(
                    _hdr(F1_26_PACKETS.pack_lap_data_packet(session_uid=9292, cars={0: {"position": 1, "current_lap": 2}}), 90.0, 4500, 5001),
                    timestamp_s=now,
                )
                sampler.tick()
                split_summary = inspect_database(split_db)
                self.assertEqual(split_summary["sample_count"], 1)
                fb_events = [ev for ev in split_summary["events"] if ev["type"] == "flashback"]
                self.assertEqual(len(fb_events), 1)
                self.assertEqual(fb_events[0]["lap"], 2)
            finally:
                buf2.close()
                conn.close()

    def test_lap_positions_and_lap_completed_rule_with_rewind_and_final_lap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lap_rule.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                with conn:
                    sid = conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('lap-rule-1', 'f1_25', 'Spa', 'race', 0.0, '{}')"
                    ).lastrowid

                tracker = ContextTracker()
                lap_sink = LapSink()
                event_sink = EventSink(rules=[LapRule()])
                sess = SessionState(game_id="f1_25", session_uid="lap-rule-1", total_laps=3)

                def _step(
                    ts: float,
                    gt: float,
                    *,
                    lap: int,
                    pos: int,
                    fuel_kg: float,
                    last_ms: int | None,
                    s1: int | None = None,
                    s2: int | None = None,
                    invalid: bool = False,
                    compound: str = "soft",
                    chequered: bool = False,
                    rewind_to: float | None = None,
                ) -> None:
                    frame = CanonicalFrame(
                        timestamp_s=ts,
                        game_time_s=gt,
                        session=sess,
                        own_car=OwnCarState(
                            current_lap=lap,
                            position=pos,
                            last_lap_time_ms=last_ms,
                            sector1_time_ms=s1,
                            sector2_time_ms=s2,
                            current_lap_invalid=invalid,
                        ),
                        fuel=FuelState(fuel_in_tank_kg=fuel_kg),
                        tyres=TyresState(compound=compound),
                        flags=FlagsState(flag=FlagType.CHEQUERED) if chequered else None,
                        native_events=[NativeEvent(code=NativeCode.CHEQUERED_FLAG, timestamp_s=ts)] if chequered else [],
                        rewind=(
                            RewindInfo(from_game_time_s=gt, to_game_time_s=rewind_to)
                            if rewind_to is not None
                            else None
                        ),
                    )
                    ctx = tracker.update(frame, session_id=sid)
                    batch = WriteBatch()
                    lap_sink.on_frame(frame, ctx, batch)
                    event_sink.on_frame(frame, ctx, batch)
                    batch.commit(conn)

                # Lap 1: starts P10, ends S2 with sectors, crosses line to Lap 2 in P8 (1:25.000)
                _step(1.0, 10.0, lap=1, pos=10, fuel_kg=20.0, last_ms=0)
                _step(2.0, 60.0, lap=1, pos=9, fuel_kg=19.0, last_ms=0, s1=28000, s2=30000)
                _step(3.0, 85.0, lap=2, pos=8, fuel_kg=18.4, last_ms=85000)

                # Lap 2: incomplete faster PB (82.000) but invalid; we will rewind it away
                _step(4.0, 140.0, lap=2, pos=7, fuel_kg=17.3, last_ms=85000, s1=27000, s2=29000, invalid=True)
                _step(5.0, 167.0, lap=3, pos=6, fuel_kg=16.8, last_ms=82000)

                # Rewind back into Lap 2 before finishing Lap 2 (gt=130.0)
                _step(6.0, 130.0, lap=2, pos=8, fuel_kg=17.5, last_ms=85000, s1=27500, s2=29500, rewind_to=130.0)
                # Re-complete Lap 2 cleanly without sectors (tests sector omission when game omits sectors) in P6, 1:23.500 (new PB!)
                tracker._lap.sector1_ms = None
                tracker._lap.sector2_ms = None
                _step(7.0, 168.5, lap=3, pos=6, fuel_kg=16.7, last_ms=83500)

                # Final Lap 3: completes on chequered flag in P5 (59.500)
                _step(8.0, 210.0, lap=3, pos=5, fuel_kg=15.5, last_ms=83500, s1=19000, s2=20000, chequered=True)
                _step(9.0, 228.0, lap=3, pos=5, fuel_kg=15.0, last_ms=59500)

                rows = conn.execute(
                    "SELECT lap_number, lap_time_ms, position_start, position_end, sector1_ms "
                    "FROM laps WHERE session_id = ? ORDER BY lap_number",
                    (sid,),
                ).fetchall()
                self.assertEqual(len(rows), 3)
                self.assertEqual((rows[0]["lap_number"], rows[0]["position_start"], rows[0]["position_end"]), (1, 10, 8))
                self.assertEqual((rows[1]["lap_number"], rows[1]["lap_time_ms"], rows[1]["position_start"], rows[1]["position_end"]), (2, 83500, 8, 6))
                self.assertIsNone(rows[1]["sector1_ms"])
                self.assertEqual((rows[2]["lap_number"], rows[2]["lap_time_ms"], rows[2]["position_start"], rows[2]["position_end"]), (3, 59500, 6, 5))

                ev_rows = conn.execute(
                    "SELECT lap, payload FROM events WHERE session_id = ? AND type = 'lap_completed' ORDER BY id",
                    (sid,),
                ).fetchall()
                self.assertEqual([r["lap"] for r in ev_rows], [1, 2, 3])

                p1 = json.loads(ev_rows[0]["payload"])
                self.assertEqual(p1["lap_time"], "1:25.000")
                self.assertEqual(p1["position_start"], 10)
                self.assertEqual(p1["position_end"], 8)
                self.assertEqual(p1["position_delta"], 2)
                self.assertAlmostEqual(p1["fuel_used_kg"], 1.6, places=3)
                self.assertTrue(p1["is_personal_best"])
                self.assertEqual(p1["delta_to_best_ms"], 0)
                self.assertIsNone(p1["delta_to_prev_ms"])
                self.assertEqual(p1["sectors"]["sector3_ms"], 27000)
                self.assertNotIn("is_final_lap", p1)

                p2 = json.loads(ev_rows[1]["payload"])
                self.assertEqual(p2["lap_time"], "1:23.500")
                self.assertTrue(p2["is_personal_best"])
                self.assertEqual(p2["delta_to_best_ms"], 0)
                self.assertEqual(p2["delta_to_prev_ms"], -1500)
                self.assertNotIn("sectors", p2)

                p3 = json.loads(ev_rows[2]["payload"])
                self.assertEqual(p3["lap_time"], "59.500")
                self.assertTrue(p3["is_personal_best"])
                self.assertEqual(p3["delta_to_prev_ms"], -24000)
                self.assertEqual(p3["position_delta"], 1)
                self.assertIs(p3["is_final_lap"], True)
            finally:
                conn.close()

    def test_lap_rule_distinguishes_session_fastest_lap_and_ftlp_tagging(self) -> None:
        ftlp_details = struct.pack("<Bf", 2, 78.9)
        ev_player = F1_25_SPEC.decode_event(
            RawEvent(
                channel="f1.event",
                data=F1_25_PACKETS.pack_event_packet("FTLP", details=ftlp_details, player_car_index=2),
                timestamp_s=10.0,
                seq=1,
            )
        )
        ev_other = F1_25_SPEC.decode_event(
            RawEvent(
                channel="f1.event",
                data=F1_25_PACKETS.pack_event_packet("FTLP", details=ftlp_details, player_car_index=0),
                timestamp_s=10.0,
                seq=2,
            )
        )
        assert ev_player is not None and ev_other is not None
        self.assertIs(ev_player.payload["is_player"], True)
        self.assertIs(ev_other.payload["is_player"], False)

        rule = LapRule()
        tracker = ContextTracker()
        sess = SessionState(game_id="f1_25", session_uid="fl-rule-1", session_type=SessionType.RACE)

        def _eval(
            ts: float,
            lap: int,
            last_ms: int,
            *,
            opp_best_ms: int = 80000,
            native_events: list[NativeEvent] = (),
            rewind_to: float | None = None,
        ) -> list[EmittedEvent]:
            frame = CanonicalFrame(
                timestamp_s=ts,
                game_time_s=ts if rewind_to is None else rewind_to,
                session=sess,
                own_car=OwnCarState(current_lap=lap, last_lap_time_ms=last_ms, position=2),
                standings=StandingsState(
                    player_car_index=0,
                    entries=[
                        DriverStanding(car_index=1, driver_name="Verstappen", position=1, current_lap=lap, last_lap_ms=opp_best_ms, best_lap_ms=opp_best_ms),
                        DriverStanding(car_index=0, driver_name="Player", position=2, current_lap=lap, last_lap_ms=last_ms),
                    ],
                ),
                native_events=list(native_events),
                rewind=RewindInfo(from_game_time_s=ts, to_game_time_s=rewind_to) if rewind_to is not None else None,
            )
            return rule.observe(frame, tracker.update(frame))

        # Lap 1 start & end -> no prev_lap_time_ms on Lap 1 so not session fastest
        self.assertEqual(_eval(10.0, 1, 0), [])
        ev_l1 = _eval(95.0, 2, 85000)
        self.assertEqual(len(ev_l1), 1)
        self.assertIs(ev_l1[0].payload["is_personal_best"], True)
        self.assertIs(ev_l1[0].payload["is_session_fastest"], False)

        # Lap 2 at 81.5s beats PB (85.0s) but not opponent (80.0s)
        ev_l2 = _eval(176.5, 3, 81500)
        self.assertEqual(len(ev_l2), 1)
        self.assertIs(ev_l2[0].payload["is_personal_best"], True)
        self.assertIs(ev_l2[0].payload["is_session_fastest"], False)

        # Lap 3 at 79.2s beats opponent's 80.0s -> is_session_fastest=True via standings fallback
        ev_l3 = _eval(255.7, 4, 79200)
        self.assertEqual(len(ev_l3), 1)
        self.assertIs(ev_l3[0].payload["is_personal_best"], True)
        self.assertIs(ev_l3[0].payload["is_session_fastest"], True)

        # Flashback rewind to gt=200.0 (before Lap 3's 79.2s) restores 80.0s benchmark
        self.assertEqual(_eval(258.0, 3, 81500, rewind_to=200.0), [])
        ev_l3_redo = _eval(262.0, 4, 80500)
        self.assertEqual(len(ev_l3_redo), 1)
        self.assertIs(ev_l3_redo[0].payload["is_personal_best"], True)
        self.assertIs(ev_l3_redo[0].payload["is_session_fastest"], False)

        # Lap 4 at 78.9s paired with FTLP(is_player=True) -> is_session_fastest=True
        ev_l4 = _eval(
            340.9,
            5,
            78900,
            native_events=[
                NativeEvent(
                    code=NativeCode.FASTEST_LAP,
                    timestamp_s=340.9,
                    payload={"vehicle_index": 0, "lap_time_s": 78.9, "is_player": True},
                )
            ],
        )
        self.assertEqual(len(ev_l4), 1)
        self.assertIs(ev_l4[0].payload["is_session_fastest"], True)
        self.assertIs(ev_l4[0].payload["is_personal_best"], True)

    def test_position_rule_debounce_pit_suppression_neighbors_and_rewind(self) -> None:
        rule = PositionRule(stable_duration_s=2.0)
        tracker = ContextTracker()
        sess = SessionState(game_id="f1_25", session_uid="pos-1")

        def _standings(pos: int) -> StandingsState:
            entries = [
                DriverStanding(car_index=1, driver_name="RivalAhead", position=pos - 1, current_lap=4, gap_to_car_ahead_s=1.0),
                DriverStanding(car_index=0, driver_name="Player", position=pos, current_lap=4, gap_to_car_ahead_s=0.45),
                DriverStanding(car_index=2, driver_name="RivalBehind", position=pos + 1, current_lap=4, gap_to_car_ahead_s=0.80),
            ]
            return StandingsState(player_car_index=0, entries=[e for e in entries if e.position >= 1])

        def _eval(
            ts: float,
            pos: int,
            *,
            in_pits: bool = False,
            lap: int = 4,
            rewind_to: float | None = None,
        ) -> list[object]:
            frame = CanonicalFrame(
                timestamp_s=ts,
                game_time_s=ts,
                session=sess,
                own_car=OwnCarState(current_lap=lap, position=pos, in_pits=in_pits),
                standings=_standings(pos),
                rewind=(
                    RewindInfo(from_game_time_s=ts, to_game_time_s=rewind_to)
                    if rewind_to is not None
                    else None
                ),
            )
            return rule.observe(frame, tracker.update(frame))

        # Baseline established at P10
        self.assertEqual(_eval(1.0, 10), [])
        # Side-by-side flicker P10 -> P9 (for 1.0s) -> P10 -> emits nothing
        self.assertEqual(_eval(2.0, 9), [])
        self.assertEqual(_eval(3.0, 10), [])

        # Multi-car start: P10 -> P8 (1.0s) -> P6, then hold P6 for >= 2.0s -> single net event 10 -> 6
        self.assertEqual(_eval(4.0, 8), [])
        self.assertEqual(_eval(5.0, 6), [])
        self.assertEqual(_eval(6.9, 6), [])
        evs = _eval(7.05, 6)
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assertEqual(ev.event_type, "position_changed")
        self.assertEqual(ev.payload["previous_position"], 10)
        self.assertEqual(ev.payload["new_position"], 6)
        self.assertEqual(ev.payload["delta"], 4)
        self.assertIs(ev.payload["after_pit_stop"], False)
        self.assertEqual(ev.payload["car_ahead"]["driver_name"], "RivalAhead")
        self.assertEqual(ev.payload["car_behind"]["driver_name"], "RivalBehind")

        # Pit stop: position drops while in_pits=True emit nothing until 2.0s after pit exit
        self.assertEqual(_eval(10.0, 8, in_pits=True), [])
        self.assertEqual(_eval(15.0, 11, in_pits=True), [])
        self.assertEqual(_eval(20.0, 11, in_pits=False), [])
        self.assertEqual(_eval(21.9, 11, in_pits=False), [])
        pit_evs = _eval(22.1, 11, in_pits=False)
        self.assertEqual(len(pit_evs), 1)
        self.assertEqual(pit_evs[0].payload["previous_position"], 6)
        self.assertEqual(pit_evs[0].payload["new_position"], 11)
        self.assertEqual(pit_evs[0].payload["delta"], -5)
        self.assertIs(pit_evs[0].payload["after_pit_stop"], True)

        # Flashback rewind keeps confirmed baseline (P11) and flags any post-rewind change with after_flashback=True
        self.assertEqual(_eval(25.0, 8, rewind_to=18.0), [])
        self.assertEqual(_eval(26.5, 8), [])
        fb_evs = _eval(27.2, 8)
        self.assertEqual(len(fb_evs), 1)
        self.assertEqual(fb_evs[0].payload["previous_position"], 11)
        self.assertEqual(fb_evs[0].payload["new_position"], 8)
        self.assertIs(fb_evs[0].payload["after_flashback"], True)

        # Returning to same confirmed pos (P8) on rewind emits nothing and clears _after_flashback
        self.assertEqual(_eval(30.0, 8, rewind_to=28.0), [])
        self.assertEqual(_eval(33.0, 8), [])

    def test_context_tracker_same_lap_flashback_preserves_lap_position_start(self) -> None:
        tracker = ContextTracker()
        sess = SessionState(game_id="f1_25", session_uid="ctx-fb-1")

        # Start Lap 1 at P17 with 30.0 kg fuel (gt=1.0)
        f1 = CanonicalFrame(
            timestamp_s=1.0,
            game_time_s=1.0,
            session=sess,
            own_car=OwnCarState(current_lap=1, position=17, last_lap_time_ms=0),
            fuel=FuelState(fuel_in_tank_kg=30.0),
        )
        tracker.update(f1)

        # Overtake up to P11 mid-lap (gt=90.0), then rewind within Lap 1 (to gt=85.0)
        f2 = CanonicalFrame(
            timestamp_s=95.0,
            game_time_s=85.0,
            session=sess,
            own_car=OwnCarState(current_lap=1, position=11, last_lap_time_ms=0),
            fuel=FuelState(fuel_in_tank_kg=28.2),
            rewind=RewindInfo(from_game_time_s=90.0, to_game_time_s=85.0),
        )
        ctx_fb = tracker.update(f2)
        self.assertTrue(ctx_fb.rewound)

        # Cross line to Lap 2 at P11 -> lap_position_start must remain P17, not overwritten to P11
        f3 = CanonicalFrame(
            timestamp_s=110.0,
            game_time_s=100.0,
            session=sess,
            own_car=OwnCarState(current_lap=2, position=11, last_lap_time_ms=99500),
            fuel=FuelState(fuel_in_tank_kg=27.9),
        )
        ctx_lap2 = tracker.update(f3)
        self.assertTrue(ctx_lap2.lap_changed)
        self.assertEqual(ctx_lap2.completed_lap_number, 1)
        self.assertEqual(ctx_lap2.lap_position_start, 17)
        self.assertAlmostEqual(ctx_lap2.lap_fuel_start_kg or 0.0, 30.0, places=2)

    def test_race_finished_deferred_until_finish_line_and_cleared_by_rewind(self) -> None:
        conn = connect_db(":memory:")
        apply_migrations(conn)
        try:
            sink = EventSink(rules=[LapRule()])
            tracker = ContextTracker()
            sess = SessionState(
                game_id="f1_25",
                session_uid="defer-chqf-1",
                session_type=SessionType.RACE,
                total_laps=5,
            )

            def _run_frame(frame: CanonicalFrame) -> list[str]:
                ctx = tracker.update(frame, session_id=1)
                batch = WriteBatch()
                sink.on_frame(frame, ctx, batch)
                return [
                    args[1]
                    for sql, args in batch.statements
                    if "INSERT INTO events" in sql
                ]

            # Start final lap 5
            self.assertEqual(
                _run_frame(
                    CanonicalFrame(
                        timestamp_s=100.0,
                        game_time_s=100.0,
                        session=sess,
                        own_car=OwnCarState(current_lap=5, last_lap_time_ms=88000, current_lap_time_ms=1000, position=1),
                    )
                ),
                [],
            )
            # Early CHQF mid-lap at gt=180.0 -> deferred (no race_finished emitted yet)
            self.assertEqual(
                _run_frame(
                    CanonicalFrame(
                        timestamp_s=180.0,
                        game_time_s=180.0,
                        session=sess,
                        own_car=OwnCarState(current_lap=5, last_lap_time_ms=88000, current_lap_time_ms=81000, position=1),
                        native_events=[NativeEvent(code=NativeCode.CHEQUERED_FLAG, timestamp_s=180.0)],
                    )
                ),
                [],
            )
            # Rewind BEFORE gt=180.0 clears pending CHQF finish
            fb_types = _run_frame(
                CanonicalFrame(
                    timestamp_s=182.0,
                    game_time_s=172.0,
                    session=sess,
                    own_car=OwnCarState(current_lap=5, last_lap_time_ms=88000, current_lap_time_ms=73000, position=1),
                    rewind=RewindInfo(from_game_time_s=180.0, to_game_time_s=172.0),
                )
            )
            self.assertEqual(fb_types, ["flashback"])

            # After the rewind cleared CHQF, the pending finish is gone, so no race_finished is emitted
            lap_only = _run_frame(
                CanonicalFrame(
                    timestamp_s=188.0,
                    game_time_s=188.0,
                    session=sess,
                    own_car=OwnCarState(current_lap=5, last_lap_time_ms=88500, current_lap_time_ms=100, position=1),
                )
            )
            self.assertNotIn("race_finished", lap_only)

            # Now test deferred CHQF followed by crossing the line in a fresh session
            sess2 = SessionState(
                game_id="f1_25",
                session_uid="defer-chqf-2",
                session_type=SessionType.RACE,
                total_laps=5,
            )
            self.assertEqual(
                _run_frame(
                    CanonicalFrame(
                        timestamp_s=200.0,
                        game_time_s=200.0,
                        session=sess2,
                        own_car=OwnCarState(current_lap=5, last_lap_time_ms=87000, current_lap_time_ms=5000, position=1),
                    )
                ),
                [],
            )
            self.assertEqual(
                _run_frame(
                    CanonicalFrame(
                        timestamp_s=270.0,
                        game_time_s=270.0,
                        session=sess2,
                        own_car=OwnCarState(current_lap=5, last_lap_time_ms=87000, current_lap_time_ms=75000, position=1),
                        native_events=[NativeEvent(code=NativeCode.CHEQUERED_FLAG, timestamp_s=270.0)],
                    )
                ),
                [],
            )
            # Cross finish line at gt=277.0 -> both lap_completed(is_final_lap) and race_finished emit on this tick
            finish_types = _run_frame(
                CanonicalFrame(
                    timestamp_s=277.0,
                    game_time_s=277.0,
                    session=sess2,
                    own_car=OwnCarState(current_lap=5, last_lap_time_ms=86500, current_lap_time_ms=200, position=1),
                )
            )
            self.assertEqual(set(finish_types), {"lap_completed", "race_finished"})
        finally:
            conn.close()

    def test_f1_marshal_zones_car_sector_and_yellow_flag_location_enrichment(self) -> None:
        dec = F1_25_SPEC.build_decoder()
        zones = [(0.0, 1), (0.35, 3), (0.55, 1), (0.80, 0)]
        pkts = {
            "f1.session": F1_25_PACKETS.pack_session_packet(
                session_uid=7777,
                track_length_m=5400,
                marshal_zones=zones,
            ),
            "f1.lap_data": F1_25_PACKETS.pack_lap_data_packet(
                session_uid=7777,
                cars={
                    0: {"position": 2, "current_lap": 5, "lap_distance_m": 1200.0, "sector": 1, "result_status": 2},
                    1: {"position": 1, "current_lap": 5, "lap_distance_m": 2100.0, "sector": 2, "result_status": 2},
                },
            ),
            "f1.participants": F1_25_PACKETS.pack_participants_packet(
                session_uid=7777,
                names={0: "Player", 1: "Leader"},
            ),
        }
        slots1 = {ch: RawSlot(ch, data, 10.0, i + 1) for i, (ch, data) in enumerate(pkts.items())}
        f1 = dec.decode(RawSnapshot(10.0, slots1))
        self.assertIsNotNone(f1.flags)
        assert f1.flags is not None
        self.assertEqual(len(f1.flags.marshal_zones), 4)
        self.assertEqual(f1.flags.marshal_zones[1].flag, FlagType.YELLOW)
        self.assertAlmostEqual(f1.flags.marshal_zones[1].start_frac, 0.35, places=2)
        self.assertIsNotNone(f1.standings)
        assert f1.standings is not None
        self.assertEqual([(e.driver_name, e.sector) for e in f1.standings.entries], [("Leader", 3), ("Player", 2)])

        rule = FlagRule(debounce_samples=2)
        tracker = ContextTracker()
        self.assertEqual(rule.observe(f1, tracker.update(f1)), [])
        slots2 = {ch: RawSlot(ch, data, 10.5, i + 10) for i, (ch, data) in enumerate(pkts.items())}
        f2 = dec.decode(RawSnapshot(10.5, slots2))
        evs = rule.observe(f2, tracker.update(f2))
        self.assertEqual([e.event_type for e in evs], ["yellow_flag"])
        payload = evs[0].payload
        self.assertEqual(payload["flag"], "yellow")
        self.assertEqual(payload["sector"], 2)
        self.assertEqual(payload["sectors"], [2])
        self.assertEqual(len(payload["zones"]), 1)
        self.assertEqual(payload["zones"][0]["zone_index"], 2)
        self.assertAlmostEqual(payload["zones"][0]["start_pct"], 35.0, places=1)
        self.assertAlmostEqual(payload["zones"][0]["end_pct"], 55.0, places=1)
        self.assertEqual(payload["zones"][0]["sector"], 2)

    def test_pit_rule_entry_exit_payloads_and_rewind(self) -> None:
        rule = PitRule()
        tracker = ContextTracker()
        sess = SessionState(
            game_id="f1_25",
            session_uid="pit-rule-1",
            session_type=SessionType.RACE,
            total_laps=20,
        )

        def _eval(
            ts: float,
            *,
            in_pits: bool,
            lap: int,
            pos: int,
            compound: str,
            age_laps: int,
            max_wear_pct: float,
            pit_stops: int,
            fuel_rem_laps: float,
            wing_fl: float = 0.0,
            rewind_to: float | None = None,
        ) -> list[object]:
            standings = StandingsState(
                player_car_index=0,
                entries=[
                    DriverStanding(
                        car_index=1,
                        driver_name="AheadCar",
                        position=pos - 1,
                        current_lap=lap,
                        gap_to_car_ahead_s=1.0,
                    ),
                    DriverStanding(
                        car_index=0,
                        driver_name="Player",
                        position=pos,
                        current_lap=lap,
                        gap_to_car_ahead_s=2.4,
                        in_pits=in_pits,
                        pit_stops=pit_stops,
                    ),
                    DriverStanding(
                        car_index=2,
                        driver_name="BehindCar",
                        position=pos + 1,
                        current_lap=lap,
                        gap_to_car_ahead_s=1.8,
                    ),
                ],
            )
            frame = CanonicalFrame(
                timestamp_s=ts,
                game_time_s=ts,
                session=sess,
                own_car=OwnCarState(
                    current_lap=lap,
                    position=pos,
                    in_pits=in_pits,
                    wing_damage_fl_pct=wing_fl,
                    wing_damage_fr_pct=0.0,
                ),
                tyres=TyresState(
                    compound=compound,
                    visual_compound=compound,
                    age_laps=age_laps,
                    fl=TyreCorner(wear_pct=max_wear_pct),
                    fr=TyreCorner(wear_pct=max_wear_pct - 2.0),
                    rl=TyreCorner(wear_pct=max_wear_pct - 4.0),
                    rr=TyreCorner(wear_pct=max_wear_pct - 4.0),
                ),
                fuel=FuelState(fuel_in_tank_kg=22.0, fuel_remaining_laps=fuel_rem_laps),
                standings=standings,
                rewind=(
                    RewindInfo(from_game_time_s=ts, to_game_time_s=rewind_to)
                    if rewind_to is not None
                    else None
                ),
            )
            return rule.observe(frame, tracker.update(frame))

        # Initial tick starting in pits emits nothing (no False -> True transition)
        self.assertEqual(
            _eval(
                1.0,
                in_pits=True,
                lap=1,
                pos=5,
                compound="soft",
                age_laps=0,
                max_wear_pct=0.0,
                pit_stops=0,
                fuel_rem_laps=18.0,
            ),
            [],
        )
        # Rewind clears prev_frame so post-rewind initial in_pits=True also emits nothing
        self.assertEqual(
            _eval(
                2.0,
                in_pits=True,
                lap=1,
                pos=5,
                compound="soft",
                age_laps=0,
                max_wear_pct=0.0,
                pit_stops=0,
                fuel_rem_laps=18.0,
                rewind_to=0.5,
            ),
            [],
        )
        # Transition True -> False without having seen entry emits pit_exit with no entry-only fields
        ex_no_entry = _eval(
            3.0,
            in_pits=False,
            lap=1,
            pos=4,
            compound="soft",
            age_laps=0,
            max_wear_pct=1.0,
            pit_stops=0,
            fuel_rem_laps=18.0,
        )
        self.assertEqual(len(ex_no_entry), 1)
        self.assertEqual(ex_no_entry[0].event_type, "pit_exit")
        self.assertNotIn("pit_lane_duration_s", ex_no_entry[0].payload)
        self.assertNotIn("position_before_pit", ex_no_entry[0].payload)

        # Rewind clears prev_frame and PitRule state cleanly
        self.assertEqual(
            _eval(
                4.0,
                in_pits=False,
                lap=10,
                pos=4,
                compound="soft",
                age_laps=9,
                max_wear_pct=52.34,
                pit_stops=0,
                fuel_rem_laps=10.5,
                rewind_to=3.0,
            ),
            [],
        )
        entry_evs = _eval(
            5.0,
            in_pits=True,
            lap=10,
            pos=4,
            compound="soft",
            age_laps=9,
            max_wear_pct=52.34,
            pit_stops=0,
            fuel_rem_laps=10.5,
            wing_fl=12.5,
        )
        self.assertEqual(len(entry_evs), 1)
        ev_in = entry_evs[0]
        self.assertEqual(ev_in.event_type, "pit_entry")
        self.assertEqual(ev_in.payload["lap"], 10)
        self.assertEqual(ev_in.payload["position"], 4)
        self.assertEqual(ev_in.payload["laps_remaining"], 10)
        self.assertEqual(ev_in.payload["tyres"], {"compound": "soft", "age_laps": 9, "max_wear_pct": 52.3})
        self.assertAlmostEqual(ev_in.payload["wing_damage_fl_pct"], 12.5, places=1)
        self.assertNotIn("wing_damage_fr_pct", ev_in.payload)

        # Staying in pits emits nothing
        self.assertEqual(
            _eval(
                15.0,
                in_pits=True,
                lap=10,
                pos=7,
                compound="medium",
                age_laps=0,
                max_wear_pct=0.0,
                pit_stops=1,
                fuel_rem_laps=10.4,
            ),
            [],
        )

        # Exiting pit lane emits pit_exit with compound swap, position delta, duration, neighbors, strategy
        exit_evs = _eval(
            26.4,
            in_pits=False,
            lap=11,
            pos=9,
            compound="medium",
            age_laps=0,
            max_wear_pct=0.2,
            pit_stops=1,
            fuel_rem_laps=10.3,
        )
        self.assertEqual(len(exit_evs), 1)
        ev_out = exit_evs[0]
        self.assertEqual(ev_out.event_type, "pit_exit")
        self.assertEqual(ev_out.payload["lap"], 11)
        self.assertEqual(ev_out.payload["position"], 9)
        self.assertEqual(ev_out.payload["position_before_pit"], 4)
        self.assertEqual(ev_out.payload["position_delta"], -5)
        self.assertAlmostEqual(ev_out.payload["pit_lane_duration_s"], 21.4, places=1)
        self.assertEqual(ev_out.payload["pit_stops"], 1)
        self.assertEqual(ev_out.payload["laps_remaining"], 9)
        self.assertEqual(ev_out.payload["previous_compound"], "soft")
        self.assertIs(ev_out.payload["tyre_changed"], True)
        self.assertEqual(ev_out.payload["tyres"], {"compound": "medium", "age_laps": 0, "max_wear_pct": 0.2})
        self.assertEqual(ev_out.payload["car_ahead"]["driver_name"], "AheadCar")
        self.assertEqual(ev_out.payload["car_behind"]["driver_name"], "BehindCar")

    def test_f1_race_fuel_margin_vs_practice_and_no_false_low_fuel(self) -> None:
        for spec, packets in ((F1_25_SPEC, F1_25_PACKETS), (F1_26_SPEC, F1_26_PACKETS)):
            decoder = spec.build_decoder()

            def _decode_step(
                *,
                seq: int,
                session_type: int,
                total_laps: int,
                lap: int,
                lap_dist: float,
                fuel_kg: float,
                mfd_rem: float,
                result_status: int = 2,
            ) -> CanonicalFrame:
                pkts = {
                    "f1.session": packets.pack_session_packet(
                        session_uid=888,
                        track_id=10,
                        session_type=session_type,
                        total_laps=total_laps,
                        track_length_m=7007,
                    ),
                    "f1.lap_data": packets.pack_lap_data_packet(
                        session_uid=888,
                        cars={
                            0: {
                                "position": 1,
                                "current_lap": lap,
                                "lap_distance_m": lap_dist,
                                "result_status": result_status,
                            }
                        },
                    ),
                    "f1.car_status": packets.pack_car_status_packet(
                        session_uid=888,
                        cars={
                            0: {
                                "fuel_in_tank_kg": fuel_kg,
                                "fuel_capacity_kg": 110.0,
                                "fuel_remaining_laps": mfd_rem,
                            }
                        },
                    ),
                }
                slots = {
                    ch: RawSlot(ch, data, float(seq), seq * 10 + i)
                    for i, (ch, data) in enumerate(pkts.items())
                }
                return decoder.decode(RawSnapshot(float(seq), slots))

            # Grid start on Lap 1 (negative lap_distance_m) in 5-lap Spa race with +3.13 MFD surplus
            f1 = _decode_step(
                seq=1, session_type=15, total_laps=5, lap=1, lap_dist=-33.57, fuel_kg=16.6, mfd_rem=3.13
            )
            assert f1.fuel is not None
            self.assertAlmostEqual(f1.fuel.fuel_margin_laps or 0.0, 3.13, places=2)
            self.assertAlmostEqual(f1.fuel.fuel_remaining_laps or 0.0, 8.13, places=2)

            # Lap 5 mid-lap (3153.15 / 7007.0 = 0.45 -> 0.55 race laps left) + 3.19 surplus = 3.74 laps
            f5 = _decode_step(
                seq=2, session_type=15, total_laps=5, lap=5, lap_dist=3153.15, fuel_kg=7.68, mfd_rem=3.19
            )
            assert f5.fuel is not None
            self.assertAlmostEqual(f5.fuel.fuel_margin_laps or 0.0, 3.19, places=2)
            self.assertAlmostEqual(f5.fuel.fuel_remaining_laps or 0.0, 3.74, places=2)

            # Finished race (result_status=3) -> 0 race laps remaining, tank range equals surplus
            f_fin = _decode_step(
                seq=3, session_type=15, total_laps=5, lap=5, lap_dist=165.8, fuel_kg=6.56, mfd_rem=3.21, result_status=3
            )
            assert f_fin.fuel is not None
            self.assertAlmostEqual(f_fin.fuel.fuel_margin_laps or 0.0, 3.21, places=2)
            self.assertAlmostEqual(f_fin.fuel.fuel_remaining_laps or 0.0, 3.21, places=2)

            # Practice session (session_type=1, total_laps=0) -> fuel_margin_laps is None, range = mfd_rem
            f_prac = _decode_step(
                seq=4, session_type=1, total_laps=0, lap=1, lap_dist=500.0, fuel_kg=14.0, mfd_rem=6.5
            )
            assert f_prac.fuel is not None
            self.assertIsNone(f_prac.fuel.fuel_margin_laps)
            self.assertAlmostEqual(f_prac.fuel.fuel_remaining_laps or 0.0, 6.5, places=2)

        # Full 5-lap F1 26 race simulation with +3.18..+3.21 surplus must emit zero low_fuel events
        rule = FuelRule(debounce_samples=1)
        tracker = ContextTracker()
        dec26 = F1_26_SPEC.build_decoder()
        emitted: list[str] = []
        for idx, (lap, dist, kg, mfd) in enumerate(
            [
                (1, -33.57, 16.60, 3.13),
                (1, 3500.0, 15.60, 3.18),
                (2, 3500.0, 13.60, 3.20),
                (3, 3500.0, 11.60, 3.19),
                (4, 3500.0, 9.60, 3.18),
                (5, 3500.0, 7.60, 3.20),
            ],
            start=1,
        ):
            pkts = {
                "f1.session": F1_26_PACKETS.pack_session_packet(
                    session_uid=909, track_id=10, session_type=15, total_laps=5, track_length_m=7007
                ),
                "f1.lap_data": F1_26_PACKETS.pack_lap_data_packet(
                    session_uid=909, cars={0: {"position": 1, "current_lap": lap, "lap_distance_m": dist}}
                ),
                "f1.car_status": F1_26_PACKETS.pack_car_status_packet(
                    session_uid=909,
                    cars={0: {"fuel_in_tank_kg": kg, "fuel_capacity_kg": 110.0, "fuel_remaining_laps": mfd}},
                ),
            }
            slots = {ch: RawSlot(ch, d, float(idx), idx * 10 + j) for j, (ch, d) in enumerate(pkts.items())}
            fr = dec26.decode(RawSnapshot(float(idx), slots))
            emitted.extend(e.event_type for e in rule.observe(fr, tracker.update(fr)))
        self.assertEqual(emitted, [])


if __name__ == "__main__":
    unittest.main()
