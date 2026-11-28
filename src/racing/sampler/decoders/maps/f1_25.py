"""EA Sports F1 25 UDP specification (m_packetFormat=2025, 22 cars) and packet builders."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Mapping

from racing.common.canonical import (
    CanonicalFrame,
    DriverStanding,
    FlagsState,
    FlagType,
    FuelState,
    MarshalZone,
    NativeCode,
    NativeEvent,
    SafetyCarStatus,
    SessionType,
    StandingsState,
)
from racing.common.config import SamplerConfig
from racing.sampler.buffers.base import RawEvent, RawSnapshot, TelemetryBuffer
from racing.sampler.decoders.components.game_clock import GameClock, SlotTiming
from racing.sampler.decoders.field_map import VIEW_KEY, FieldMapDecoder, FieldSpec
from racing.sampler.decoders.maps.f1_penalties import describe_penalty
from racing.sampler.decoders.overrides import FrameOverride
from racing.sampler.game_spec import GameSpec

MAX_MARSHAL_ZONES = 21
_FUEL_MIX_NAMES: dict[int, str] = {0: "lean", 1: "standard", 2: "rich", 3: "max"}
MAX_WEATHER_SAMPLES = 64

PACKET_SESSION = 1
PACKET_LAP_DATA = 2
PACKET_EVENT = 3
PACKET_PARTICIPANTS = 4
PACKET_CAR_TELEMETRY = 6
PACKET_CAR_STATUS = 7
PACKET_CAR_DAMAGE = 10

F1_HEADER_STRUCT = struct.Struct("<HBBBBBQfIIBB")  # 29 bytes
_SESSION_CORE_STRUCT = struct.Struct("<BbbBHBbBHHBBBBBB")  # 19 bytes
_MARSHAL_ZONE_STRUCT = struct.Struct("<fb")  # 5 bytes
_WEATHER_SAMPLE_STRUCT = struct.Struct("<BBBbbbbB")  # 8 bytes
_SESSION_POST_WEATHER_STRUCT = struct.Struct("<BBIII14BI33B12Bff")  # 85 bytes -> total 753 bytes
_LAP_DATA_STRUCT = struct.Struct("<IIHBHBHBHBfffBBBBBBBBBBBBBBBHHBfB")  # 57 bytes

_SESSION_HEADER_OFFSET = F1_HEADER_STRUCT.size
_MARSHAL_OFFSET = _SESSION_HEADER_OFFSET + _SESSION_CORE_STRUCT.size
_SAFETY_CAR_OFFSET = _MARSHAL_OFFSET + MAX_MARSHAL_ZONES * _MARSHAL_ZONE_STRUCT.size

_TRACK_NAMES: dict[int, str] = {
    0: "Melbourne",
    1: "Paul Ricard",
    2: "Shanghai",
    3: "Sakhir",
    4: "Catalunya",
    5: "Monaco",
    6: "Montreal",
    7: "Silverstone",
    9: "Hungaroring",
    10: "Spa",
    11: "Monza",
    12: "Singapore",
    13: "Suzuka",
    14: "Abu Dhabi",
    15: "Austin",
    16: "Interlagos",
    17: "Red Bull Ring",
    18: "Sochi",
    19: "Mexico",
    20: "Baku",
    26: "Zandvoort",
    27: "Imola",
    29: "Jeddah",
    30: "Miami",
    31: "Las Vegas",
    32: "Losail",
    39: "Silverstone (Reverse)",
    40: "Austria (Reverse)",
    41: "Zandvoort (Reverse)",
    42: "Madrid",
}

_WEATHER_NAMES: dict[int, str] = {
    0: "clear",
    1: "light_cloud",
    2: "overcast",
    3: "light_rain",
    4: "heavy_rain",
    5: "storm",
}

_ACTUAL_COMPOUNDS: dict[int, str] = {
    16: "C5",
    17: "C4",
    18: "C3",
    19: "C2",
    20: "C1",
    21: "C0",
    22: "C6",
    7: "inter",
    8: "wet",
}

_VISUAL_COMPOUNDS: dict[int, str] = {
    16: "soft",
    17: "medium",
    18: "hard",
    7: "inter",
    8: "wet",
}

_ZONE_FLAGS: dict[int, FlagType] = {
    -1: FlagType.NONE,
    0: FlagType.NONE,
    1: FlagType.GREEN,
    2: FlagType.BLUE,
    3: FlagType.YELLOW,
}

_SAFETY_CAR_MAP: dict[int, SafetyCarStatus] = {
    0: SafetyCarStatus.NONE,
    1: SafetyCarStatus.FULL,
    2: SafetyCarStatus.VIRTUAL,
    3: SafetyCarStatus.FORMATION,
}


@dataclass(frozen=True)
class F1Header:
    """Decoded 29-byte F1 UDP packet header (shared across F1 25 and F1 26)."""

    packet_format: int
    game_year: int
    game_major: int
    game_minor: int
    packet_version: int
    packet_id: int
    session_uid: int
    session_time: float
    frame_identifier: int
    overall_frame_identifier: int
    player_car_index: int
    secondary_player_car_index: int


def parse_f1_header(payload: bytes) -> F1Header:
    """Unpack the 29-byte F1 packet header."""
    if len(payload) < F1_HEADER_STRUCT.size:
        raise ValueError(f"Packet shorter than F1 header ({len(payload)} bytes)")
    return F1Header(*F1_HEADER_STRUCT.unpack_from(payload, 0))


def _map_session_type(raw_type: int) -> SessionType:
    if 1 <= raw_type <= 4:
        return SessionType.PRACTICE
    if 5 <= raw_type <= 14:
        return SessionType.QUALIFYING
    if 15 <= raw_type <= 17:
        return SessionType.RACE
    return SessionType.UNKNOWN


class F1Packets:
    """The decoder's F1 view: parses each packet slot at most once per payload.

    Extractors and overrides share it, so a packet read by several fields and overrides in a
    tick is parsed once. It reads from the snapshot it is given, which is the one the game
    clock has already filtered for stale (pre-flashback) slots.
    """

    def __init__(self, spec: F125Spec) -> None:
        self.spec = spec
        self._cache: dict[str, tuple[bytes, Any]] = {}

    def parse(self, channel: str, payload: bytes) -> Any:
        entry = self._cache.get(channel)
        if entry is not None and entry[0] is payload:
            return entry[1]
        parsed = self.spec.parsers()[channel](payload)
        self._cache[channel] = (payload, parsed)
        return parsed

    def get(self, raw: RawSnapshot, channel: str) -> Any | None:
        slot = raw.slots.get(channel)
        return self.parse(channel, slot.data) if slot is not None else None

    def player(self, raw: RawSnapshot, channel: str) -> tuple[Any, ...] | None:
        """The player's car entry of a per-car packet."""
        parsed = self.get(raw, channel)
        return self.spec._player_car(parsed) if parsed is not None else None


def _cached_parse(channel: str, payload: bytes, cache: Mapping[str, Any]) -> Any:
    return cache[VIEW_KEY].parse(channel, payload)


def _combine_ms(ms_part: int, min_part: int) -> int:
    return int(min_part) * 60_000 + int(ms_part)


class F125Spec(GameSpec):
    """F1 25 UDP specification (22 cars, 57B ParticipantData, 60B CarTelemetry, 55B CarStatus, 46B CarDamage)."""

    game_id: str = "f1_25"
    transport: ClassVar[str] = "udp"
    packet_format: int = 2025
    game_year: int = 25
    max_cars: int = 22

    # ParticipantData: 57 bytes (name len = 32, 4 * LiveryColour = 12 bytes)
    participant_struct: struct.Struct = struct.Struct("<BBBBBBB32sBBHBB12s")
    # CarTelemetryData: 60 bytes (uint16 m_engineTemperature at index 22)
    car_telemetry_struct: struct.Struct = struct.Struct("<HfffBbHBBH4H4B4BH4f4B")
    # CarStatusData: 55 bytes
    car_status_struct: struct.Struct = struct.Struct("<BBBBBfffHHBBHBBBbfffBfffB")
    # CarDamageData: 46 bytes (includes m_tyreBlisters[4] before FL/FR wing damage at indices 16/17)
    car_damage_struct: struct.Struct = struct.Struct("<4f4B4B4B18B")
    lap_data_struct: struct.Struct = _LAP_DATA_STRUCT

    ers_modes: dict[int, str] = {
        0: "none",
        1: "medium",
        2: "hotlap",
        3: "overtake",
    }
    ers_max_store_energy_j: float = 4_000_000.0
    ers_max_deploy_per_lap_j: float = 4_000_000.0
    ers_deployed_field_index: int = 23
    ers_harvest_limit_field_index: int | None = None

    # F1 event packet codes the decoder reports; others (BUTN, ...) are dropped.
    event_codes: dict[str, NativeCode] = {
        "SSTA": NativeCode.SESSION_STARTED,
        "SEND": NativeCode.SESSION_ENDED,
        "STLG": NativeCode.START_LIGHTS,
        "LGOT": NativeCode.LIGHTS_OUT,
        "CHQF": NativeCode.CHEQUERED_FLAG,
        "RDFL": NativeCode.RED_FLAG,
        "SCAR": NativeCode.SAFETY_CAR,
        "FTLP": NativeCode.FASTEST_LAP,
        "RCWN": NativeCode.RACE_WINNER,
        "RTMT": NativeCode.RETIREMENT,
        "COLL": NativeCode.COLLISION,
        "OVTK": NativeCode.OVERTAKE,
        "SPTP": NativeCode.SPEED_TRAP,
        "FLBK": NativeCode.FLASHBACK,
        "PENA": NativeCode.PENALTY_ISSUED,
        "DTSV": NativeCode.DRIVE_THROUGH_SERVED,
        "SGSV": NativeCode.STOP_GO_SERVED,
        "DRSE": NativeCode.DRS_ENABLED,
        "DRSD": NativeCode.DRS_DISABLED,
    }

    packet_channels: dict[int, tuple[str, bool]] = {
        PACKET_SESSION: ("f1.session", False),
        PACKET_LAP_DATA: ("f1.lap_data", False),
        PACKET_EVENT: ("f1.event", True),
        PACKET_PARTICIPANTS: ("f1.participants", False),
        PACKET_CAR_TELEMETRY: ("f1.car_telemetry", False),
        PACKET_CAR_STATUS: ("f1.car_status", False),
        PACKET_CAR_DAMAGE: ("f1.car_damage", False),
    }

    def classify_packet(self, payload: bytes) -> tuple[str, bool]:
        """Classify a raw UDP datagram as (channel, is_event)."""
        if len(payload) < F1_HEADER_STRUCT.size:
            return ("f1.unknown", False)
        packet_id = payload[6]
        return self.packet_channels.get(packet_id, (f"f1.packet_{packet_id}", False))

    def parse_session_packet(self, payload: bytes) -> dict[str, Any]:
        hdr = parse_f1_header(payload)
        core = _SESSION_CORE_STRUCT.unpack_from(payload, _SESSION_HEADER_OFFSET)
        weather_id = core[0]
        track_temp = float(core[1])
        air_temp = float(core[2])
        total_laps = int(core[3])
        track_length = float(core[4])
        session_type = _map_session_type(int(core[5]))
        track_id = int(core[6])
        session_time_left = float(core[8])
        num_zones = min(int(core[15]), MAX_MARSHAL_ZONES)

        zones: list[tuple[float, FlagType]] = []
        for idx in range(num_zones):
            offset = _MARSHAL_OFFSET + idx * _MARSHAL_ZONE_STRUCT.size
            zone_start, zone_flag_id = _MARSHAL_ZONE_STRUCT.unpack_from(payload, offset)
            zones.append((float(zone_start), _ZONE_FLAGS.get(int(zone_flag_id), FlagType.NONE)))

        sc_raw = int(payload[_SAFETY_CAR_OFFSET]) if len(payload) > _SAFETY_CAR_OFFSET else 0
        rain_pct = 0.0
        if len(payload) >= _SAFETY_CAR_OFFSET + 3 + _WEATHER_SAMPLE_STRUCT.size:
            num_samples = int(payload[_SAFETY_CAR_OFFSET + 2])
            if num_samples > 0:
                sample = _WEATHER_SAMPLE_STRUCT.unpack_from(payload, _SAFETY_CAR_OFFSET + 3)
                rain_pct = float(sample[7])
        elif weather_id >= 3:
            rain_pct = {3: 35.0, 4: 75.0, 5: 100.0}.get(weather_id, 0.0)

        return {
            "header": hdr,
            "weather_condition": _WEATHER_NAMES.get(weather_id, f"weather_{weather_id}"),
            "track_temp_c": track_temp,
            "air_temp_c": air_temp,
            "total_laps": total_laps,
            "track_length_m": track_length,
            "session_type": session_type,
            "track_name": _TRACK_NAMES.get(track_id, f"track_{track_id}"),
            "session_time_left_s": session_time_left,
            "marshal_zones": zones,
            "safety_car": _SAFETY_CAR_MAP.get(sc_raw, SafetyCarStatus.NONE),
            "rain_pct": rain_pct,
        }

    def _parse_car_array(
        self,
        payload: bytes,
        item_struct: struct.Struct,
    ) -> tuple[F1Header, list[tuple[Any, ...]]]:
        hdr = parse_f1_header(payload)
        base = F1_HEADER_STRUCT.size
        cars: list[tuple[Any, ...]] = []
        for idx in range(self.max_cars):
            offset = base + idx * item_struct.size
            if offset + item_struct.size > len(payload):
                break
            cars.append(item_struct.unpack_from(payload, offset))
        return hdr, cars

    def parse_lap_data_packet(self, payload: bytes) -> dict[str, Any]:
        hdr, cars = self._parse_car_array(payload, self.lap_data_struct)
        return {"header": hdr, "cars": cars}

    def parse_participants_packet(self, payload: bytes) -> dict[str, Any]:
        hdr = parse_f1_header(payload)
        num_active = int(payload[F1_HEADER_STRUCT.size])
        base = F1_HEADER_STRUCT.size + 1
        names: dict[int, str] = {}
        for idx in range(min(num_active, self.max_cars)):
            offset = base + idx * self.participant_struct.size
            if offset + self.participant_struct.size > len(payload):
                break
            fields = self.participant_struct.unpack_from(payload, offset)
            raw_name = fields[7].split(b"\x00", 1)[0]
            names[idx] = raw_name.decode("utf-8", errors="replace").strip()
        return {"header": hdr, "num_active": num_active, "names": names}

    def parse_car_telemetry_packet(self, payload: bytes) -> dict[str, Any]:
        hdr, cars = self._parse_car_array(payload, self.car_telemetry_struct)
        return {"header": hdr, "cars": cars}

    def parse_car_status_packet(self, payload: bytes) -> dict[str, Any]:
        hdr, cars = self._parse_car_array(payload, self.car_status_struct)
        return {"header": hdr, "cars": cars}

    def parse_car_damage_packet(self, payload: bytes) -> dict[str, Any]:
        hdr, cars = self._parse_car_array(payload, self.car_damage_struct)
        return {"header": hdr, "cars": cars}

    @staticmethod
    def _player_car(parsed: dict[str, Any]) -> tuple[Any, ...] | None:
        idx = parsed["header"].player_car_index
        cars = parsed["cars"]
        if 0 <= idx < len(cars):
            return cars[idx]
        return None

    def _decode_event_details(self, code: str, details: bytes) -> dict[str, Any]:
        if code == "PENA" and len(details) >= 7:
            p_type, inf_type, veh_idx, other_idx, time_s, lap_num, places = struct.unpack_from(
                "<BBBBBBB", details, 0
            )
            decoded = describe_penalty(p_type, inf_type, time_s, places)
            out: dict[str, Any] = {
                **decoded,
                "penalty_type": p_type,
                "infringement_type": inf_type,
                "vehicle_index": veh_idx,
                "lap": lap_num,
            }
            if other_idx != 255:
                out["other_vehicle_index"] = other_idx
            return out
        if code == "FTLP" and len(details) >= 5:
            veh_idx, lap_time = struct.unpack_from("<Bf", details, 0)
            return {"vehicle_index": veh_idx, "lap_time_s": round(float(lap_time), 3)}
        if code == "SCAR" and len(details) >= 2:
            sc_type, ev_type = struct.unpack_from("<BB", details, 0)
            return {"safety_car_type": sc_type, "event_type": ev_type}
        if code == "DRSD" and len(details) >= 1:
            return {"reason": int(details[0])}
        if code == "SGSV" and len(details) >= 5:
            veh_idx, stop_time = struct.unpack_from("<Bf", details, 0)
            return {"vehicle_index": veh_idx, "stop_time_s": round(float(stop_time), 3)}
        if code == "RTMT" and len(details) >= 2:
            return {"vehicle_index": int(details[0]), "reason": int(details[1])}
        if code == "COLL" and len(details) >= 2:
            return {"vehicle1_index": int(details[0]), "vehicle2_index": int(details[1])}
        if code == "FLBK" and len(details) >= 8:
            fb_frame, fb_time = struct.unpack_from("<If", details, 0)
            return {
                "flashback_frame_identifier": int(fb_frame),
                "flashback_session_time_s": float(fb_time),
            }
        return {}

    def decode_event(self, raw_event: RawEvent) -> NativeEvent | None:
        """Decode an F1 PacketEventData (packetId=3) payload into a NativeEvent."""
        if len(raw_event.data) < F1_HEADER_STRUCT.size + 4:
            return None
        header = parse_f1_header(raw_event.data)
        offset = F1_HEADER_STRUCT.size
        code = raw_event.data[offset : offset + 4].decode("ascii", errors="replace")
        native = self.event_codes.get(code)
        if native is None:
            return None
        details = raw_event.data[offset + 4 :]
        payload = self._decode_event_details(code, details)
        if code in ("PENA", "FTLP", "SGSV") and "vehicle_index" in payload:
            payload["is_player"] = int(payload["vehicle_index"]) == int(header.player_car_index)
        return NativeEvent(
            code=native,
            timestamp_s=raw_event.timestamp_s,
            payload=payload,
        )

    def parsers(self) -> dict[str, Callable[[bytes], Any]]:
        """Packet slot channel -> parser."""
        return {
            "f1.session": self.parse_session_packet,
            "f1.lap_data": self.parse_lap_data_packet,
            "f1.participants": self.parse_participants_packet,
            "f1.car_telemetry": self.parse_car_telemetry_packet,
            "f1.car_status": self.parse_car_status_packet,
            "f1.car_damage": self.parse_car_damage_packet,
        }

    def build_field_map(self) -> dict[str, FieldSpec]:
        """Build the field map bound to this specification's struct parsers."""

        def session_field(key: str) -> Callable[[bytes, Mapping[str, Any]], Any]:
            def extract(payload: bytes, cache: Mapping[str, Any]) -> Any:
                parsed = _cached_parse("f1.session", payload, cache)
                if key == "session_uid":
                    return str(parsed["header"].session_uid)
                return parsed[key]

            return extract

        def lap_field(
            index: int,
            transform: Callable[[Any], Any] | None = None,
        ) -> Callable[[bytes, Mapping[str, Any]], Any]:
            def extract(payload: bytes, cache: Mapping[str, Any]) -> Any:
                parsed = _cached_parse("f1.lap_data", payload, cache)
                car = self._player_car(parsed)
                if car is None:
                    return None
                val = car[index]
                return transform(val) if transform is not None else val

            return extract

        def lap_sector_ms(ms_idx: int, min_idx: int) -> Callable[[bytes, Mapping[str, Any]], Any]:
            def extract(payload: bytes, cache: Mapping[str, Any]) -> Any:
                parsed = _cached_parse("f1.lap_data", payload, cache)
                car = self._player_car(parsed)
                if car is None:
                    return None
                total = _combine_ms(car[ms_idx], car[min_idx])
                return total if total > 0 else None

            return extract

        def telemetry_field(index: int) -> Callable[[bytes, Mapping[str, Any]], Any]:
            def extract(payload: bytes, cache: Mapping[str, Any]) -> Any:
                parsed = _cached_parse("f1.car_telemetry", payload, cache)
                car = self._player_car(parsed)
                return car[index] if car is not None else None

            return extract

        def status_field(
            index: int,
            transform: Callable[[Any], Any] | None = None,
        ) -> Callable[[bytes, Mapping[str, Any]], Any]:
            def extract(payload: bytes, cache: Mapping[str, Any]) -> Any:
                parsed = _cached_parse("f1.car_status", payload, cache)
                car = self._player_car(parsed)
                if car is None:
                    return None
                val = car[index]
                return transform(val) if transform is not None else val

            return extract

        def damage_field(index: int) -> Callable[[bytes, Mapping[str, Any]], Any]:
            def extract(payload: bytes, cache: Mapping[str, Any]) -> Any:
                parsed = _cached_parse("f1.car_damage", payload, cache)
                car = self._player_car(parsed)
                return car[index] if car is not None else None

            return extract

        game_id = self.game_id
        ers_modes = self.ers_modes
        max_store_j = self.ers_max_store_energy_j
        max_deploy_j = self.ers_max_deploy_per_lap_j

        field_map = {
            # session
            "session.game_id": FieldSpec("f1.session", lambda _p, _c: game_id),
            "session.session_uid": FieldSpec("f1.session", session_field("session_uid")),
            "session.session_type": FieldSpec("f1.session", session_field("session_type")),
            "session.track_name": FieldSpec("f1.session", session_field("track_name")),
            "session.total_laps": FieldSpec(
                "f1.session", session_field("total_laps"), min_val=0, max_val=200
            ),
            "session.session_time_left_s": FieldSpec(
                "f1.session", session_field("session_time_left_s"), min_val=0.0
            ),
            "session.track_length_m": FieldSpec(
                "f1.session", session_field("track_length_m"), min_val=0.0, max_val=30000.0
            ),
            # weather
            "weather.air_temp_c": FieldSpec(
                "f1.session", session_field("air_temp_c"), min_val=-40.0, max_val=80.0
            ),
            "weather.track_temp_c": FieldSpec(
                "f1.session", session_field("track_temp_c"), min_val=-40.0, max_val=90.0
            ),
            "weather.weather_condition": FieldSpec("f1.session", session_field("weather_condition")),
            "weather.rain_pct": FieldSpec(
                "f1.session", session_field("rain_pct"), min_val=0.0, max_val=100.0
            ),
            # flags
            "flags.safety_car": FieldSpec("f1.session", session_field("safety_car")),
            # own_car from lap_data
            "own_car.last_lap_time_ms": FieldSpec(
                "f1.lap_data", lap_field(0, lambda v: int(v) or None), min_val=0
            ),
            "own_car.current_lap_time_ms": FieldSpec("f1.lap_data", lap_field(1), min_val=0),
            "own_car.sector1_time_ms": FieldSpec("f1.lap_data", lap_sector_ms(2, 3), min_val=0),
            "own_car.sector2_time_ms": FieldSpec("f1.lap_data", lap_sector_ms(4, 5), min_val=0),
            "own_car.lap_distance_m": FieldSpec(
                "f1.lap_data", lap_field(10), min_val=-500.0, max_val=30000.0
            ),
            "own_car.position": FieldSpec(
                "f1.lap_data", lap_field(13), min_val=1, max_val=self.max_cars
            ),
            "own_car.current_lap": FieldSpec(
                "f1.lap_data", lap_field(14), min_val=1, max_val=200
            ),
            "own_car.in_pits": FieldSpec("f1.lap_data", lap_field(15, lambda v: int(v) > 0)),
            "own_car.sector": FieldSpec(
                "f1.lap_data", lap_field(17, lambda v: int(v) + 1), min_val=1, max_val=3
            ),
            "own_car.current_lap_invalid": FieldSpec(
                "f1.lap_data", lap_field(18, lambda v: int(v) > 0)
            ),
            # own_car from car_telemetry
            "own_car.speed_kph": FieldSpec(
                "f1.car_telemetry", telemetry_field(0), transform=float, min_val=0.0, max_val=450.0
            ),
            "own_car.gear": FieldSpec("f1.car_telemetry", telemetry_field(5), min_val=-1, max_val=8),
            "own_car.rpm": FieldSpec("f1.car_telemetry", telemetry_field(6), min_val=0, max_val=20000),
            "own_car.drs_active": FieldSpec(
                "f1.car_telemetry", lambda p, c: bool(telemetry_field(7)(p, c))
            ),
            # tyres from car_telemetry (order: RL=0, RR=1, FL=2, FR=3)
            "tyres.rl.surface_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(14), transform=float, min_val=-20.0, max_val=220.0
            ),
            "tyres.rr.surface_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(15), transform=float, min_val=-20.0, max_val=220.0
            ),
            "tyres.fl.surface_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(16), transform=float, min_val=-20.0, max_val=220.0
            ),
            "tyres.fr.surface_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(17), transform=float, min_val=-20.0, max_val=220.0
            ),
            "tyres.rl.inner_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(18), transform=float, min_val=-20.0, max_val=220.0
            ),
            "tyres.rr.inner_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(19), transform=float, min_val=-20.0, max_val=220.0
            ),
            "tyres.fl.inner_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(20), transform=float, min_val=-20.0, max_val=220.0
            ),
            "tyres.fr.inner_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(21), transform=float, min_val=-20.0, max_val=220.0
            ),
            "tyres.rl.pressure_psi": FieldSpec(
                "f1.car_telemetry", telemetry_field(23), transform=float, min_val=10.0, max_val=40.0
            ),
            "tyres.rr.pressure_psi": FieldSpec(
                "f1.car_telemetry", telemetry_field(24), transform=float, min_val=10.0, max_val=40.0
            ),
            "tyres.fl.pressure_psi": FieldSpec(
                "f1.car_telemetry", telemetry_field(25), transform=float, min_val=10.0, max_val=40.0
            ),
            "tyres.fr.pressure_psi": FieldSpec(
                "f1.car_telemetry", telemetry_field(26), transform=float, min_val=10.0, max_val=40.0
            ),
            # brakes from car_telemetry (order: RL=10, RR=11, FL=12, FR=13)
            "tyres.rl.brake_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(10), transform=float, min_val=-20.0, max_val=1500.0
            ),
            "tyres.rr.brake_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(11), transform=float, min_val=-20.0, max_val=1500.0
            ),
            "tyres.fl.brake_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(12), transform=float, min_val=-20.0, max_val=1500.0
            ),
            "tyres.fr.brake_temp_c": FieldSpec(
                "f1.car_telemetry", telemetry_field(13), transform=float, min_val=-20.0, max_val=1500.0
            ),
            # driver aids & settings from car_status
            "own_car.tc_level": FieldSpec("f1.car_status", status_field(0), min_val=0, max_val=2),
            "own_car.abs_level": FieldSpec("f1.car_status", status_field(1), min_val=0, max_val=1),
            "own_car.engine_map": FieldSpec(
                "f1.car_status",
                status_field(2, lambda v: _FUEL_MIX_NAMES.get(int(v), f"mix_{v}")),
            ),
            "own_car.brake_bias_pct": FieldSpec(
                "f1.car_status", status_field(3), transform=float, min_val=30.0, max_val=80.0
            ),
            # fuel & car status
            "own_car.pit_limiter": FieldSpec(
                "f1.car_status", status_field(4, lambda v: bool(v))
            ),
            "fuel.fuel_in_tank_kg": FieldSpec(
                "f1.car_status", status_field(5), transform=float, min_val=0.0, max_val=200.0
            ),
            "fuel.fuel_capacity_kg": FieldSpec(
                "f1.car_status", status_field(6), transform=float, min_val=0.0, max_val=200.0
            ),
            "own_car.drs_allowed": FieldSpec(
                "f1.car_status", status_field(11, lambda v: bool(v))
            ),
            "tyres.compound": FieldSpec(
                "f1.car_status",
                status_field(13, lambda v: _ACTUAL_COMPOUNDS.get(int(v), f"C_{v}")),
            ),
            "tyres.visual_compound": FieldSpec(
                "f1.car_status",
                status_field(14, lambda v: _VISUAL_COMPOUNDS.get(int(v), f"vis_{v}")),
            ),
            "tyres.age_laps": FieldSpec(
                "f1.car_status", status_field(15), min_val=0, max_val=200
            ),
            "own_car.ers_deploy_mode": FieldSpec(
                "f1.car_status", status_field(20, lambda v: ers_modes.get(int(v), "none"))
            ),
            "own_car.ers_store_energy_j": FieldSpec(
                "f1.car_status",
                status_field(19),
                transform=float,
                min_val=0.0,
                max_val=10_000_000.0,
            ),
            "own_car.ers_max_store_energy_j": FieldSpec(
                "f1.car_status", lambda _p, _c: max_store_j
            ),
            "own_car.ers_harvested_mguk_j": FieldSpec(
                "f1.car_status",
                status_field(21),
                transform=float,
                min_val=0.0,
                max_val=20_000_000.0,
            ),
            "own_car.ers_harvested_mguh_j": FieldSpec(
                "f1.car_status",
                status_field(22),
                transform=float,
                min_val=0.0,
                max_val=20_000_000.0,
            ),
            "own_car.ers_deployed_this_lap_j": FieldSpec(
                "f1.car_status",
                status_field(self.ers_deployed_field_index),
                transform=float,
                min_val=0.0,
                max_val=20_000_000.0,
            ),
            "own_car.ers_max_deploy_per_lap_j": FieldSpec(
                "f1.car_status", lambda _p, _c: max_deploy_j
            ),
            # car_damage (tyre wear 0..3, blisters 12..15, FL wing=16, FR wing=17)
            "tyres.rl.wear_pct": FieldSpec(
                "f1.car_damage", damage_field(0), transform=float, min_val=0.0, max_val=100.0
            ),
            "tyres.rr.wear_pct": FieldSpec(
                "f1.car_damage", damage_field(1), transform=float, min_val=0.0, max_val=100.0
            ),
            "tyres.fl.wear_pct": FieldSpec(
                "f1.car_damage", damage_field(2), transform=float, min_val=0.0, max_val=100.0
            ),
            "tyres.fr.wear_pct": FieldSpec(
                "f1.car_damage", damage_field(3), transform=float, min_val=0.0, max_val=100.0
            ),
            "own_car.wing_damage_fl_pct": FieldSpec(
                "f1.car_damage", damage_field(16), transform=float, min_val=0.0, max_val=100.0
            ),
            "own_car.wing_damage_fr_pct": FieldSpec(
                "f1.car_damage", damage_field(17), transform=float, min_val=0.0, max_val=100.0
            ),
        }
        if self.ers_harvest_limit_field_index is not None:
            field_map["own_car.ers_harvest_limit_per_lap_j"] = FieldSpec(
                "f1.car_status",
                status_field(self.ers_harvest_limit_field_index),
                transform=float,
                min_val=0.0,
                max_val=20_000_000.0,
            )
        return field_map

    def overrides(self) -> list[FrameOverride[F1Packets]]:
        return [FlagsOverride(), StandingsOverride(), FuelOverride()]

    def extract_slot_timing(self, _channel: str, payload: bytes) -> SlotTiming | None:
        """Extract simulation timestamp and frame counters from an F1 packet header."""
        if len(payload) < F1_HEADER_STRUCT.size:
            return None
        hdr = parse_f1_header(payload)
        return SlotTiming(
            session_uid=str(hdr.session_uid) if hdr.session_uid else None,
            game_time_s=float(hdr.session_time),
            frame_id=int(hdr.frame_identifier),
            overall_frame_id=int(hdr.overall_frame_identifier),
        )

    def build_base_live_buffer(self, cfg: SamplerConfig) -> TelemetryBuffer:
        from racing.sampler.decoders.maps.f1 import f1_udp_buffer  # f1.py builds on this module

        return f1_udp_buffer(cfg)

    def build_decoder(self) -> F1Decoder:
        return F1Decoder(
            packets=F1Packets(self),
            game_id=self.game_id,
            field_map=self.build_field_map(),
            event_decoder=self.decode_event,
            overrides=self.overrides(),
            clock=GameClock(self.extract_slot_timing),
        )


class F1Decoder(FieldMapDecoder):
    """FieldMapDecoder whose view is the shared F1Packets parse cache."""

    def __init__(self, *, packets: F1Packets, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._packets = packets

    def prepare(self, raw: RawSnapshot) -> tuple[RawSnapshot, F1Packets]:
        return raw, self._packets


# ---------------------------------------------------------------------- overrides


def _zone_sector_flags(zones: list[tuple[float, FlagType]]) -> tuple[FlagType, FlagType, FlagType]:
    """Per-sector flag: the last non-clear marshal zone flag in each third of the lap."""
    sectors = [FlagType.NONE, FlagType.NONE, FlagType.NONE]
    for start, flag in zones:
        if flag != FlagType.NONE:
            sectors[min(2, max(0, int(start * 3.0)))] = flag
    return sectors[0], sectors[1], sectors[2]


class FlagsOverride(FrameOverride[F1Packets]):
    """Track flag from the player's FIA flag and the marshal zones; sector and zone flags."""

    channels = frozenset({"f1.session", "f1.car_status"})
    provides = ("flags.flag", "flags.sector_flags", "flags.marshal_zones")

    def apply(self, view: F1Packets, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        flags = frame.flags or FlagsState()
        zone_flags: list[FlagType] = []
        formation_lap = False
        sess = view.get(raw, "f1.session")
        if sess is not None:
            zones = sess["marshal_zones"]
            # Formation lap, or the session's first packets before marshal zones exist (the
            # formation status arrives ~1 s after the player's formation yellow).
            formation_lap = sess.get("safety_car") == SafetyCarStatus.FORMATION or not zones
            zone_flags = [flag for _start, flag in zones]
            flags.sector_flags = _zone_sector_flags(zones)
            flags.marshal_zones = [MarshalZone(start_frac=round(float(start), 4), flag=flag) for start, flag in zones]

        car = view.player(raw, "f1.car_status")
        fia_flag = _ZONE_FLAGS.get(int(car[16]), FlagType.NONE) if car is not None else FlagType.NONE
        if formation_lap and fia_flag == FlagType.YELLOW:
            # F1 shows the player a yellow for the whole formation lap (no overtaking).
            # Hazard yellows still come through the marshal zones.
            fia_flag = FlagType.NONE

        if fia_flag != FlagType.NONE:
            flags.flag = fia_flag
        elif FlagType.YELLOW in zone_flags:
            flags.flag = FlagType.YELLOW
        # Zone blue is not player-specific; a player blue flag comes from m_vehicleFiaFlags.
        elif FlagType.GREEN in zone_flags:
            flags.flag = FlagType.GREEN
        else:
            flags.flag = FlagType.NONE
        frame.flags = flags


class StandingsOverride(FrameOverride[F1Packets]):
    """Every classified car from lap data, with names and visual compounds."""

    channels = frozenset({"f1.lap_data", "f1.participants", "f1.car_status"})
    provides = ("standings.player_car_index", "standings.entries")

    def apply(self, view: F1Packets, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        lap_parsed = view.get(raw, "f1.lap_data")
        if lap_parsed is None:
            return
        participants = view.get(raw, "f1.participants")
        names: dict[int, str] = participants["names"] if participants is not None else {}
        status = view.get(raw, "f1.car_status")
        compounds = {
            idx: _VISUAL_COMPOUNDS.get(int(car[14]), f"compound_{car[14]}")
            for idx, car in enumerate(status["cars"])
        } if status is not None else {}

        entries: list[DriverStanding] = []
        for idx, car in enumerate(lap_parsed["cars"]):
            pos = int(car[13])
            result_status = int(car[26])
            if pos <= 0 or result_status in (0, 1):
                continue
            raw_sec = int(car[17])
            entries.append(
                DriverStanding(
                    car_index=idx,
                    driver_name=names.get(idx) or f"Car {idx}",
                    position=pos,
                    current_lap=int(car[14]),
                    lap_distance_m=float(car[10]),
                    last_lap_ms=int(car[0]) or None,
                    best_lap_ms=None,
                    gap_to_leader_s=_combine_ms(car[8], car[9]) / 1000.0 if pos > 1 else 0.0,
                    gap_to_car_ahead_s=_combine_ms(car[6], car[7]) / 1000.0 if pos > 1 else 0.0,
                    in_pits=int(car[15]) > 0,
                    tyre_compound=compounds.get(idx),
                    pit_stops=int(car[16]),
                    sector=(raw_sec + 1) if 0 <= raw_sec <= 2 else None,
                )
            )
        entries.sort(key=lambda item: item.position)
        frame.standings = StandingsState(player_car_index=lap_parsed["header"].player_car_index, entries=entries)


class FuelOverride(FrameOverride[F1Packets]):
    """Fuel margin from the MFD value (laps of fuel beyond the finish) and laps remaining."""

    channels = frozenset({"f1.car_status", "f1.lap_data", "f1.session"})
    provides = ("fuel.fuel_remaining_laps", "fuel.fuel_margin_laps")
    freshness = {"fuel": ("f1.car_status",)}

    def apply(self, view: F1Packets, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        car = view.player(raw, "f1.car_status")
        if car is None:
            return
        raw_mfd = float(car[7])
        if not (-20.0 <= raw_mfd <= 200.0):
            return
        sess = frame.session
        if sess is None:
            return

        fuel = frame.fuel or FuelState()
        if sess.session_type == SessionType.RACE and sess.total_laps is not None and sess.total_laps > 0:
            fuel.fuel_margin_laps = raw_mfd
            lap_car = view.player(raw, "f1.lap_data")
            player_finished = lap_car is not None and int(lap_car[26]) >= 3
            curr_lap = frame.own_car.current_lap if frame.own_car is not None else None
            if curr_lap is not None:
                if player_finished or curr_lap > sess.total_laps:
                    race_laps_remaining = 0.0
                else:
                    lap_dist = frame.own_car.lap_distance_m if frame.own_car is not None else None
                    track_len = sess.track_length_m
                    lap_frac = (
                        min(1.0, max(0.0, lap_dist / track_len))
                        if lap_dist is not None and track_len is not None and track_len > 0.0
                        else 0.0
                    )
                    race_laps_remaining = max(0.0, (sess.total_laps - curr_lap + 1) - lap_frac)
                fuel.fuel_remaining_laps = round(max(0.0, race_laps_remaining + raw_mfd), 4)
        else:
            fuel.fuel_margin_laps = None
            fuel.fuel_remaining_laps = max(0.0, raw_mfd)
        frame.fuel = fuel


F1_25_SPEC = F125Spec()
