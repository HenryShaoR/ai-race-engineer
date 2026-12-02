"""F1 UDP packet encoders for tests: build packets the F1 decoders parse.

``F1PacketWriter`` packs with a spec's struct formats; ``F126PacketWriter`` adds F1 26's
extra session tail, car status fields and car telemetry 2 packet.
"""

from __future__ import annotations

import struct
from collections.abc import Mapping
from typing import Any

from racing.sampler.games.f1.f1_25 import (
    F1_25_SPEC,
    F1_HEADER_STRUCT,
    MARSHAL_ZONE_STRUCT,
    MAX_MARSHAL_ZONES,
    MAX_WEATHER_SAMPLES,
    PACKET_CAR_DAMAGE,
    PACKET_CAR_STATUS,
    PACKET_CAR_TELEMETRY,
    PACKET_EVENT,
    PACKET_LAP_DATA,
    PACKET_MOTION,
    PACKET_PARTICIPANTS,
    PACKET_SESSION,
    PACKET_SESSION_HISTORY,
    SESSION_CORE_STRUCT,
    SESSION_POST_WEATHER_STRUCT,
    WEATHER_SAMPLE_STRUCT,
    F125Spec,
)
from racing.sampler.games.f1.f1_26 import (
    ACTIVE_AERO_ZONE_STRUCT,
    DRS_ZONE_STRUCT,
    F1_26_SPEC,
    MAX_ACTIVE_AERO_ZONES,
    MAX_DRS_ZONES,
    PACKET_CAR_TELEMETRY_2,
    F126Spec,
)
from racing.sampler.games.f1.records import LAP_HISTORY, MAX_LAPS_IN_HISTORY, SESSION_HISTORY_SUMMARY, wheels


class F1PacketWriter:
    def __init__(self, spec: F125Spec) -> None:
        self.spec = spec

    def pack_header(
        self,
        *,
        packet_id: int,
        session_uid: int = 123456789,
        session_time: float = 0.0,
        frame_identifier: int = 1,
        player_car_index: int = 0,
    ) -> bytes:
        """Pack a 29-byte F1 UDP header using this spec's packet_format and game_year."""
        return F1_HEADER_STRUCT.pack(
            self.spec.packet_format,
            self.spec.game_year,
            1,
            0,
            1,
            packet_id,
            session_uid,
            session_time,
            frame_identifier,
            frame_identifier,
            player_car_index,
            255,
        )

    def _session_tail_bytes(self, **_kwargs: Any) -> bytes:
        return b""

    def pack_session_packet(
        self,
        *,
        session_uid: int = 123456789,
        frame_identifier: int = 1,
        player_car_index: int = 0,
        weather: int = 0,
        track_temp_c: int = 34,
        air_temp_c: int = 23,
        total_laps: int = 53,
        track_length_m: int = 5793,
        session_type: int = 15,
        track_id: int = 11,
        session_time_left_s: int = 3600,
        safety_car_status: int = 0,
        marshal_zones: list[tuple[float, int]] | None = None,
        rain_chance_pct: int = 0,
        **extra_tail: Any,
    ) -> bytes:
        """Build a full-size PacketSessionData payload (753B for F1 25, 926B for F1 26)."""
        zones = list(marshal_zones or [])
        header = self.pack_header(
            packet_id=PACKET_SESSION,
            session_uid=session_uid,
            frame_identifier=frame_identifier,
            player_car_index=player_car_index,
        )
        core = SESSION_CORE_STRUCT.pack(
            weather,
            track_temp_c,
            air_temp_c,
            total_laps,
            track_length_m,
            session_type,
            track_id,
            0,
            session_time_left_s,
            5400,
            80,
            0,
            0,
            255,
            0,
            len(zones),
        )
        zone_bytes = bytearray()
        for idx in range(MAX_MARSHAL_ZONES):
            if idx < len(zones):
                zone_bytes.extend(MARSHAL_ZONE_STRUCT.pack(zones[idx][0], zones[idx][1]))
            else:
                zone_bytes.extend(MARSHAL_ZONE_STRUCT.pack(0.0, 0))

        weather_bytes = bytearray()
        for idx in range(MAX_WEATHER_SAMPLES):
            if idx == 0:
                weather_bytes.extend(
                    WEATHER_SAMPLE_STRUCT.pack(
                        session_type, 0, weather, track_temp_c, 2, air_temp_c, 2, rain_chance_pct
                    )
                )
            else:
                weather_bytes.extend(WEATHER_SAMPLE_STRUCT.pack(0, 0, 0, 0, 0, 0, 0, 0))

        post_weather = SESSION_POST_WEATHER_STRUCT.pack(
            *([0] * 65),
            0.0,
            0.0,
        )
        return (
            header
            + core
            + bytes(zone_bytes)
            + struct.pack("<BBB", safety_car_status, 0, 1)
            + bytes(weather_bytes)
            + post_weather
            + self._session_tail_bytes(**extra_tail)
        )

    def pack_lap_data_packet(
        self,
        *,
        cars: Mapping[int, Mapping[str, Any]],
        session_uid: int = 123456789,
        frame_identifier: int = 1,
        player_car_index: int = 0,
    ) -> bytes:
        """Build a PacketLapData payload (1285B for F1 25, 1399B for F1 26)."""
        header = self.pack_header(
            packet_id=PACKET_LAP_DATA,
            session_uid=session_uid,
            frame_identifier=frame_identifier,
            player_car_index=player_car_index,
        )
        body = bytearray()
        for idx in range(self.spec.max_cars):
            d = cars.get(idx, {})
            s1_total = int(d.get("sector1_ms", 0))
            s2_total = int(d.get("sector2_ms", 0))
            ahead_ms = int(float(d.get("gap_ahead_s", 0.0)) * 1000)
            leader_ms = int(float(d.get("gap_leader_s", 0.0)) * 1000)
            body.extend(
                self.spec.lap_data.pack(
                    int(d.get("last_lap_ms", 0)),
                    int(d.get("current_lap_ms", 0)),
                    s1_total % 60_000,
                    s1_total // 60_000,
                    s2_total % 60_000,
                    s2_total // 60_000,
                    ahead_ms % 60_000,
                    ahead_ms // 60_000,
                    leader_ms % 60_000,
                    leader_ms // 60_000,
                    float(d.get("lap_distance_m", 0.0)),
                    float(d.get("total_distance_m", 0.0)),
                    0.0,
                    int(d.get("position", 0)),
                    int(d.get("current_lap", 1)),
                    int(d.get("pit_status", 0)),
                    int(d.get("num_pit_stops", 0)),
                    int(d.get("sector", 0)),
                    int(bool(d.get("lap_invalid", False))),
                    0,
                    0,
                    0,
                    0,
                    0,
                    int(d.get("position", 0)),
                    1,
                    int(d.get("result_status", 2 if idx in cars else 0)),
                    0,
                    0,
                    0,
                    0,
                    0.0,
                    0,
                )
            )
        return header + bytes(body) + b"\xff\xff"

    def pack_session_history_packet(
        self,
        *,
        car_index: int,
        laps: list[tuple[int, int, int, int]],
        best_lap: int = 0,
        best_sector_laps: tuple[int, int, int] = (0, 0, 0),
        session_uid: int = 123456789,
    ) -> bytes:
        """Build a PacketSessionHistoryData payload (1460 B): ``laps`` are (lap, S1, S2, S3) in ms."""
        header = self.pack_header(packet_id=PACKET_SESSION_HISTORY, session_uid=session_uid)
        body = bytearray(SESSION_HISTORY_SUMMARY.pack(car_index, len(laps), 0, best_lap, *best_sector_laps))
        for lap_ms, *sectors in laps[:MAX_LAPS_IN_HISTORY]:
            split = [part for ms in sectors for part in (ms % 60_000, ms // 60_000)]
            body.extend(LAP_HISTORY.pack(lap_ms, *split, 0x0F))
        body.extend(bytes(LAP_HISTORY.size * (MAX_LAPS_IN_HISTORY - min(len(laps), MAX_LAPS_IN_HISTORY)) + 8 * 3))
        return header + bytes(body)

    def pack_participants_packet(
        self,
        *,
        names: Mapping[int, str],
        session_uid: int = 123456789,
        frame_identifier: int = 1,
        player_car_index: int = 0,
    ) -> bytes:
        """Build a PacketParticipantsData payload (1284B for F1 25, 1470B for F1 26)."""
        header = self.pack_header(
            packet_id=PACKET_PARTICIPANTS,
            session_uid=session_uid,
            frame_identifier=frame_identifier,
            player_car_index=player_car_index,
        )
        num_active = max(names.keys(), default=-1) + 1
        body = bytearray([num_active])
        for idx in range(self.spec.max_cars):
            raw_name = names.get(idx, "").encode("utf-8")[:32].ljust(32, b"\x00")
            body.extend(
                self.spec.participant_struct.pack(
                    0, idx, 255, 0, 0, idx + 1, 1, raw_name, 1, 1, 0, 0, 0, b"\x00" * 12
                )
            )
        return header + bytes(body)

    def pack_car_telemetry_packet(
        self,
        *,
        cars: Mapping[int, Mapping[str, Any]],
        session_uid: int = 123456789,
        frame_identifier: int = 1,
        player_car_index: int = 0,
    ) -> bytes:
        """Build a PacketCarTelemetryData payload (1352B for F1 25, 1448B for F1 26)."""
        header = self.pack_header(
            packet_id=PACKET_CAR_TELEMETRY,
            session_uid=session_uid,
            frame_identifier=frame_identifier,
            player_car_index=player_car_index,
        )
        body = bytearray()
        for idx in range(self.spec.max_cars):
            d = cars.get(idx, {})
            surf = d.get("surface_temps", (90, 90, 92, 92))
            inner = d.get("inner_temps", (95, 95, 97, 97))
            press = d.get("pressures", (22.0, 22.0, 23.0, 23.0))
            body.extend(
                self.spec.car_telemetry.pack(
                    int(d.get("speed_kph", 0)),
                    0.8,
                    0.0,
                    0.0,
                    0,
                    int(d.get("gear", 1)),
                    int(d.get("rpm", 8000)),
                    int(bool(d.get("drs_active", False))),
                    50,
                    0,
                    *(int(t) for t in d.get("brake_temps", (350, 350, 400, 400))),
                    int(surf[0]),
                    int(surf[1]),
                    int(surf[2]),
                    int(surf[3]),
                    int(inner[0]),
                    int(inner[1]),
                    int(inner[2]),
                    int(inner[3]),
                    int(d.get("engine_temp_c", 100)),
                    float(press[0]),
                    float(press[1]),
                    float(press[2]),
                    float(press[3]),
                    0,
                    0,
                    0,
                    0,
                )
            )
        return header + bytes(body) + b"\xff\xff\x00"

    def _car_status_pack_args(self, d: Mapping[str, Any]) -> tuple[Any, ...]:
        return (
            int(d.get("traction_control", 1)),
            int(d.get("anti_lock_brakes", 0)),
            int(d.get("fuel_mix", 1)),
            int(d.get("front_brake_bias", 56)),
            int(bool(d.get("pit_limiter", False))),
            float(d.get("fuel_in_tank_kg", 50.0)),
            float(d.get("fuel_capacity_kg", 110.0)),
            float(d.get("fuel_remaining_laps", 15.0)),
            15000,
            3500,
            8,
            int(bool(d.get("drs_allowed", False))),
            0,
            int(d.get("actual_compound", 17)),
            int(d.get("visual_compound", 17)),
            int(d.get("tyres_age_laps", 0)),
            int(d.get("fia_flags", 0)),
            400000.0,
            120000.0,
            float(d.get("ers_store_energy_j", 2_000_000.0)),
            int(d.get("ers_deploy_mode", 1)),
            float(d.get("ers_harvested_mguk_j", 0.0)),
            float(d.get("ers_harvested_mguh_j", 0.0)),
            float(d.get("ers_deployed_this_lap_j", 0.0)),
            0,
        )

    def pack_car_status_packet(
        self,
        *,
        cars: Mapping[int, Mapping[str, Any]],
        session_uid: int = 123456789,
        frame_identifier: int = 1,
        player_car_index: int = 0,
    ) -> bytes:
        """Build a PacketCarStatusData payload (1239B for F1 25, 1445B for F1 26)."""
        header = self.pack_header(
            packet_id=PACKET_CAR_STATUS,
            session_uid=session_uid,
            frame_identifier=frame_identifier,
            player_car_index=player_car_index,
        )
        body = bytearray()
        for idx in range(self.spec.max_cars):
            body.extend(self.spec.car_status.pack(*self._car_status_pack_args(cars.get(idx, {}))))
        return header + bytes(body)

    def pack_car_damage_packet(
        self,
        *,
        cars: Mapping[int, Mapping[str, Any]],
        session_uid: int = 123456789,
        frame_identifier: int = 1,
        player_car_index: int = 0,
    ) -> bytes:
        """Build a PacketCarDamageData payload (1041B for F1 25, 1133B for F1 26)."""
        header = self.pack_header(
            packet_id=PACKET_CAR_DAMAGE,
            session_uid=session_uid,
            frame_identifier=frame_identifier,
            player_car_index=player_car_index,
        )
        record = self.spec.car_damage
        body = bytearray()
        for idx in range(self.spec.max_cars):
            d = cars.get(idx, {})
            wear = d.get("tyres_wear", (5.0, 5.0, 6.0, 6.0))
            values = dict.fromkeys(record.type._fields, 0)
            values.update(zip(wheels("tyre_wear"), (float(w) for w in wear), strict=True))
            values["front_left_wing_damage"] = int(d.get("fl_wing_damage", 0))
            values["front_right_wing_damage"] = int(d.get("fr_wing_damage", 0))
            # Any other CarDamage field by its record name, e.g. floor_damage=30.
            values.update({k: v for k, v in d.items() if k in values})
            body.extend(record.pack(*values.values()))
        return header + bytes(body)

    def pack_motion_packet(
        self,
        *,
        cars: Mapping[int, tuple[float, float]],
        session_uid: int = 123456789,
        frame_identifier: int = 1,
        player_car_index: int = 0,
    ) -> bytes:
        """Build a PacketMotionData payload: each car's (world_x, world_z); the rest zero."""
        header = self.pack_header(
            packet_id=PACKET_MOTION,
            session_uid=session_uid,
            frame_identifier=frame_identifier,
            player_car_index=player_car_index,
        )
        body = bytearray()
        for idx in range(self.spec.max_cars):
            record = self.spec.car_motion
            values = dict.fromkeys(record.type._fields, 0)
            values["world_x"], values["world_z"] = cars.get(idx, (0.0, 0.0))
            body.extend(record.pack(*values.values()))
        return header + bytes(body)

    def pack_event_packet(
        self,
        code: str,
        details: bytes = b"",
        *,
        session_uid: int = 123456789,
        frame_identifier: int = 1,
        player_car_index: int = 0,
    ) -> bytes:
        """Build a 45-byte PacketEventData payload."""
        header = self.pack_header(
            packet_id=PACKET_EVENT,
            session_uid=session_uid,
            frame_identifier=frame_identifier,
            player_car_index=player_car_index,
        )
        code_bytes = code.encode("ascii")[:4].ljust(4, b" ")
        padded_details = details[:12].ljust(12, b"\x00")
        return header + code_bytes + padded_details


class F126PacketWriter(F1PacketWriter):
    spec: F126Spec

    def _session_tail_bytes(self, **kwargs: Any) -> bytes:
        full_zones = list(kwargs.get("active_aero_zones_full") or ())
        partial_zones = list(kwargs.get("active_aero_zones_partial") or ())
        drs_zones = list(kwargs.get("drs_zones") or ())

        buf = bytearray()
        buf.extend(struct.pack("<BB", int(kwargs.get("active_aero_track_status", 0)), len(full_zones)))
        for idx in range(MAX_ACTIVE_AERO_ZONES):
            start, end = full_zones[idx] if idx < len(full_zones) else (0.0, 0.0)
            buf.extend(ACTIVE_AERO_ZONE_STRUCT.pack(float(start), float(end)))

        buf.extend(struct.pack("<B", len(partial_zones)))
        for idx in range(MAX_ACTIVE_AERO_ZONES):
            start, end = partial_zones[idx] if idx < len(partial_zones) else (0.0, 0.0)
            buf.extend(ACTIVE_AERO_ZONE_STRUCT.pack(float(start), float(end)))

        buf.extend(struct.pack("<B", len(drs_zones)))
        for idx in range(MAX_DRS_ZONES):
            start, end = drs_zones[idx] if idx < len(drs_zones) else (0.0, 0.0)
            buf.extend(DRS_ZONE_STRUCT.pack(float(start), float(end)))

        buf.extend(
            struct.pack(
                "<fBBBBB",
                float(kwargs.get("start_reaction_time", 0.0)),
                0,
                0,
                0,
                0,
                0,
            )
        )
        return bytes(buf)

    def _car_status_pack_args(self, d: Mapping[str, Any]) -> tuple[Any, ...]:
        base = super()._car_status_pack_args(d)
        # Insert m_ersHarvestLimitPerLap (float) right after m_ersHarvestedThisLapMGUH (index 22).
        return (*base[:23], float(d.get("ers_harvest_limit_per_lap", 8_500_000.0)), *base[23:])

    def pack_car_telemetry2_packet(
        self,
        *,
        cars: Mapping[int, Mapping[str, Any]],
        session_uid: int = 123456789,
        frame_identifier: int = 1,
        player_car_index: int = 0,
    ) -> bytes:
        """Build a 269-byte F1 26 PacketCarTelemetry2Data payload."""
        header = self.pack_header(
            packet_id=PACKET_CAR_TELEMETRY_2,
            session_uid=session_uid,
            frame_identifier=frame_identifier,
            player_car_index=player_car_index,
        )
        body = bytearray()
        for idx in range(self.spec.max_cars):
            d = cars.get(idx, {})
            body.extend(
                self.spec.car_telemetry2.pack(
                    int(d.get("active_aero_mode", 0)),
                    int(bool(d.get("active_aero_available", False))),
                    int(d.get("active_aero_activation_distance", 0)),
                    int(bool(d.get("overtake_available", False))),
                    int(bool(d.get("overtake_active", False))),
                    int(d.get("overtake_activation_distance", 0)),
                    int(bool(d.get("regulations_2026", True))),
                    int(bool(d.get("driving_wrong_way", False))),
                )
            )
        return header + bytes(body)


F1_25_PACKETS = F1PacketWriter(F1_25_SPEC)
F1_26_PACKETS = F126PacketWriter(F1_26_SPEC)


def sample_f1_packets(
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
