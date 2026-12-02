"""EA Sports F1 25 UDP specification (m_packetFormat=2025, 22 cars): packets, field map and overrides."""

from __future__ import annotations

import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from operator import attrgetter
from typing import Any, ClassVar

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
from racing.common.race_math import lap_fraction, race_laps_remaining
from racing.common.units import ms_to_s
from racing.sampler.buffers.base import RawEvent, RawSnapshot, TelemetryBuffer
from racing.sampler.decoders.components.game_clock import GameClock, SlotTiming
from racing.sampler.decoders.field_map import VIEW_KEY, FieldMapDecoder, FieldSpec
from racing.sampler.decoders.overrides import FrameOverride
from racing.sampler.game_spec import GameSpec
from racing.sampler.games.f1.history import BestTimes, CarBests
from racing.sampler.games.f1.penalties import describe_penalty
from racing.sampler.games.f1.records import (
    CAR_DAMAGE,
    CAR_MOTION,
    CAR_STATUS_25,
    CAR_TELEMETRY_25,
    F1_WHEELS,
    LAP_DATA,
    LAP_HISTORY,
    MAX_LAPS_IN_HISTORY,
    SESSION_HISTORY_SUMMARY,
    CarRecord,
)

MAX_MARSHAL_ZONES = 21
_FUEL_MIX_NAMES: dict[int, str] = {0: "lean", 1: "standard", 2: "rich", 3: "max"}
MAX_WEATHER_SAMPLES = 64

PACKET_MOTION = 0
PACKET_SESSION = 1
PACKET_LAP_DATA = 2
PACKET_EVENT = 3
PACKET_PARTICIPANTS = 4
PACKET_CAR_TELEMETRY = 6
PACKET_CAR_STATUS = 7
PACKET_CAR_DAMAGE = 10
PACKET_SESSION_HISTORY = 11

F1_HEADER_STRUCT = struct.Struct("<HBBBBBQfIIBB")  # 29 bytes
SESSION_CORE_STRUCT = struct.Struct("<BbbBHBbBHHBBBBBB")  # 19 bytes
MARSHAL_ZONE_STRUCT = struct.Struct("<fb")  # 5 bytes
WEATHER_SAMPLE_STRUCT = struct.Struct("<BBBbbbbB")  # 8 bytes
SESSION_POST_WEATHER_STRUCT = struct.Struct("<BBIII14BI33B12Bff")  # 85 bytes -> total 753 bytes

_SESSION_HEADER_OFFSET = F1_HEADER_STRUCT.size
_MARSHAL_OFFSET = _SESSION_HEADER_OFFSET + SESSION_CORE_STRUCT.size
_SAFETY_CAR_OFFSET = _MARSHAL_OFFSET + MAX_MARSHAL_ZONES * MARSHAL_ZONE_STRUCT.size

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
# CarDamage fields that make up aero_damage_pct (the worst of them).
_AERO_DAMAGE_FIELDS = (
    "front_left_wing_damage", "front_right_wing_damage", "rear_wing_damage",
    "floor_damage", "diffuser_damage", "sidepod_damage",
)


def _aero_damage(car: Any) -> int:
    return max(getattr(car, name) for name in _AERO_DAMAGE_FIELDS)


# Rain falling now, from the weather name (the forecast's chance of rain is rain_chance_pct).
_RAIN_NOW_PCT: dict[int, float] = {3: 35.0, 4: 75.0, 5: 100.0}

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

# Safety car event (SCAR): type 1 full, 2 virtual, 3 formation; event 0 deployed, 1 returning
# (in this lap), 2 returned, 3 resume race.
_SC_TYPES_ON_TRACK = (1, 2)
_SC_DEPLOYED = 0
_SC_RETURNING = 1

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
        # Latched from the safety car event's "returning" until the status goes back to none.
        self.safety_car_ending = False
        # Each car's best lap and sectors: history packets come one car at a time.
        self.bests = BestTimes()

    def observe_history(self, raw: RawSnapshot) -> None:
        """Keep the bests of the car whose session history packet is in this snapshot."""
        # Recordings made before the channel had a name stored it as the generic "f1.packet_11".
        slot = raw.slots.get(HISTORY) or raw.slots.get(HISTORY_UNNAMED)
        if slot is None:
            return
        try:
            bests = self.parse(HISTORY, slot.data)
        except (ValueError, struct.error):
            return
        self.bests.record(parse_f1_header(slot.data).session_uid, bests)

    def observe_events(self, raw: RawSnapshot) -> None:
        """Track the safety car event: "returning" (in this lap) latches, a new deployment clears."""
        for raw_event in raw.events:
            native = self.spec.decode_event(raw_event)
            if native is None or native.code != NativeCode.SAFETY_CAR:
                continue
            if int(native.payload.get("safety_car_type", 0)) not in _SC_TYPES_ON_TRACK:
                continue  # the formation lap's car
            phase = int(native.payload.get("event_type", -1))
            if phase == _SC_RETURNING:
                self.safety_car_ending = True
            elif phase == _SC_DEPLOYED:
                self.safety_car_ending = False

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

    def player(self, raw: RawSnapshot, channel: str) -> Any | None:
        """The player's car entry of a per-car packet."""
        parsed = self.get(raw, channel)
        return self.spec.player_car(parsed) if parsed is not None else None


SESSION = "f1.session"
LAP_DATA_CH = "f1.lap_data"
TELEMETRY = "f1.car_telemetry"
STATUS = "f1.car_status"
DAMAGE = "f1.car_damage"
MOTION = "f1.motion"
# Recordings made before the motion packet was decoded carry it under its packet id.
MOTION_UNNAMED = f"f1.packet_{PACKET_MOTION}"
HISTORY = "f1.session_history"
HISTORY_UNNAMED = f"f1.packet_{PACKET_SESSION_HISTORY}"

FieldReader = Callable[[bytes, Mapping[str, Any]], Any]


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
    car_telemetry: CarRecord = CAR_TELEMETRY_25
    car_status: CarRecord = CAR_STATUS_25
    car_damage: CarRecord = CAR_DAMAGE
    car_motion: CarRecord = CAR_MOTION
    lap_data: CarRecord = LAP_DATA

    ers_modes: dict[int, str] = {
        0: "none",
        1: "medium",
        2: "hotlap",
        3: "overtake",
    }
    ers_max_store_energy_j: float = 4_000_000.0
    ers_max_deploy_per_lap_j: float = 4_000_000.0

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
        PACKET_MOTION: ("f1.motion", False),
        PACKET_SESSION: ("f1.session", False),
        PACKET_LAP_DATA: ("f1.lap_data", False),
        PACKET_EVENT: ("f1.event", True),
        PACKET_PARTICIPANTS: ("f1.participants", False),
        PACKET_CAR_TELEMETRY: ("f1.car_telemetry", False),
        PACKET_CAR_STATUS: ("f1.car_status", False),
        PACKET_CAR_DAMAGE: ("f1.car_damage", False),
        PACKET_SESSION_HISTORY: ("f1.session_history", False),
    }

    def classify_packet(self, payload: bytes) -> tuple[str, bool]:
        """Classify a raw UDP datagram as (channel, is_event)."""
        if len(payload) < F1_HEADER_STRUCT.size:
            return ("f1.unknown", False)
        packet_id = payload[6]
        return self.packet_channels.get(packet_id, (f"f1.packet_{packet_id}", False))

    def parse_session_packet(self, payload: bytes) -> dict[str, Any]:
        hdr = parse_f1_header(payload)
        core = SESSION_CORE_STRUCT.unpack_from(payload, _SESSION_HEADER_OFFSET)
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
            offset = _MARSHAL_OFFSET + idx * MARSHAL_ZONE_STRUCT.size
            zone_start, zone_flag_id = MARSHAL_ZONE_STRUCT.unpack_from(payload, offset)
            zones.append((float(zone_start), _ZONE_FLAGS.get(int(zone_flag_id), FlagType.NONE)))

        sc_raw = int(payload[_SAFETY_CAR_OFFSET]) if len(payload) > _SAFETY_CAR_OFFSET else 0
        rain_chance_pct: float | None = None
        if len(payload) >= _SAFETY_CAR_OFFSET + 3 + WEATHER_SAMPLE_STRUCT.size:
            num_samples = int(payload[_SAFETY_CAR_OFFSET + 2])
            if num_samples > 0:
                sample = WEATHER_SAMPLE_STRUCT.unpack_from(payload, _SAFETY_CAR_OFFSET + 3)
                rain_chance_pct = float(sample[7])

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
            "rain_pct": _RAIN_NOW_PCT.get(weather_id, 0.0),
            "rain_chance_pct": rain_chance_pct,
        }

    def _parse_car_array(self, payload: bytes, record: CarRecord) -> tuple[F1Header, list[Any]]:
        hdr = parse_f1_header(payload)
        base = F1_HEADER_STRUCT.size
        cars: list[Any] = []
        for idx in range(self.max_cars):
            offset = base + idx * record.size
            if offset + record.size > len(payload):
                break
            cars.append(record.unpack_from(payload, offset))
        return hdr, cars

    def parse_motion_packet(self, payload: bytes) -> dict[str, Any]:
        hdr, cars = self._parse_car_array(payload, self.car_motion)
        return {"header": hdr, "cars": cars}

    def parse_lap_data_packet(self, payload: bytes) -> dict[str, Any]:
        hdr, cars = self._parse_car_array(payload, self.lap_data)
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
        hdr, cars = self._parse_car_array(payload, self.car_telemetry)
        return {"header": hdr, "cars": cars}

    def parse_car_status_packet(self, payload: bytes) -> dict[str, Any]:
        hdr, cars = self._parse_car_array(payload, self.car_status)
        return {"header": hdr, "cars": cars}

    def parse_car_damage_packet(self, payload: bytes) -> dict[str, Any]:
        hdr, cars = self._parse_car_array(payload, self.car_damage)
        return {"header": hdr, "cars": cars}

    def parse_session_history_packet(self, payload: bytes) -> CarBests:
        """One car's best lap and sectors, read from the laps the packet names as its bests."""
        offset = F1_HEADER_STRUCT.size
        summary = SESSION_HISTORY_SUMMARY.unpack_from(payload, offset)
        offset += SESSION_HISTORY_SUMMARY.size
        held = min(summary.num_laps, MAX_LAPS_IN_HISTORY, (len(payload) - offset) // LAP_HISTORY.size)

        def lap(number: int) -> Any | None:
            return LAP_HISTORY.unpack_from(payload, offset + (number - 1) * LAP_HISTORY.size) if 1 <= number <= held else None

        def sector(n: int) -> int | None:
            row = lap(getattr(summary, f"best_sector{n}_lap_num"))
            ms = _combine_ms(getattr(row, f"sector{n}_ms_part"), getattr(row, f"sector{n}_minutes_part")) if row else 0
            return ms or None  # 0: not set yet

        best = lap(summary.best_lap_time_lap_num)
        return CarBests(int(summary.car_idx), (int(best.lap_time_in_ms) or None) if best else None,
                        (sector(1), sector(2), sector(3)))

    @staticmethod
    def player_car(parsed: dict[str, Any]) -> Any | None:
        """The player's car record in a parsed per-car packet, or None for an out-of-range index."""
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
            "f1.motion": self.parse_motion_packet,
            "f1.session": self.parse_session_packet,
            "f1.lap_data": self.parse_lap_data_packet,
            "f1.participants": self.parse_participants_packet,
            "f1.car_telemetry": self.parse_car_telemetry_packet,
            "f1.car_status": self.parse_car_status_packet,
            "f1.car_damage": self.parse_car_damage_packet,
            "f1.session_history": self.parse_session_history_packet,
        }

    def build_field_map(self) -> dict[str, FieldSpec]:
        """Build the field map bound to this specification's records."""

        def player(channel: str, read: Callable[[Any], Any]) -> Callable[[bytes, Mapping[str, Any]], Any]:
            def extract(payload: bytes, cache: Mapping[str, Any]) -> Any:
                car = self.player_car(_cached_parse(channel, payload, cache))
                return read(car) if car is not None else None

            return extract

        def session(key: str) -> Callable[[bytes, Mapping[str, Any]], Any]:
            return lambda payload, cache: _cached_parse(SESSION, payload, cache)[key]

        def lap(read: Callable[[Any], Any]) -> FieldReader:
            return player(LAP_DATA_CH, read)

        def tel(name: str) -> FieldReader:
            return player(TELEMETRY, attrgetter(name))

        def status(read: Callable[[Any], Any] | str) -> FieldReader:
            return player(STATUS, attrgetter(read) if isinstance(read, str) else read)

        def damage(name: str) -> FieldReader:
            return player(DAMAGE, attrgetter(name))

        def sector_ms(n: int) -> FieldReader:
            def read(car: Any) -> int | None:
                total = _combine_ms(getattr(car, f"sector{n}_ms_part"), getattr(car, f"sector{n}_minutes_part"))
                return total if total > 0 else None

            return lap(read)

        game_id = self.game_id
        ers_modes = self.ers_modes
        max_store_j = self.ers_max_store_energy_j
        max_deploy_j = self.ers_max_deploy_per_lap_j
        drs = tel("drs")
        ers_j = dict(transform=float, min_val=0.0, max_val=20_000_000.0)

        field_map: dict[str, FieldSpec] = {
            # session
            "session.game_id": FieldSpec(SESSION, lambda _p, _c: game_id),
            "session.session_uid": FieldSpec(
                SESSION, lambda p, c: str(_cached_parse(SESSION, p, c)["header"].session_uid)
            ),
            "session.session_type": FieldSpec(SESSION, session("session_type")),
            "session.track_name": FieldSpec(SESSION, session("track_name")),
            "session.total_laps": FieldSpec(SESSION, session("total_laps"), min_val=0, max_val=200),
            "session.session_time_left_s": FieldSpec(SESSION, session("session_time_left_s"), min_val=0.0),
            "session.track_length_m": FieldSpec(SESSION, session("track_length_m"), min_val=0.0, max_val=30000.0),
            # weather
            "weather.air_temp_c": FieldSpec(SESSION, session("air_temp_c"), min_val=-40.0, max_val=80.0),
            "weather.track_temp_c": FieldSpec(SESSION, session("track_temp_c"), min_val=-40.0, max_val=90.0),
            "weather.weather_condition": FieldSpec(SESSION, session("weather_condition")),
            "weather.rain_pct": FieldSpec(SESSION, session("rain_pct"), min_val=0.0, max_val=100.0),
            "weather.rain_chance_pct": FieldSpec(SESSION, session("rain_chance_pct"), min_val=0.0, max_val=100.0),
            # flags
            "flags.safety_car": FieldSpec(SESSION, session("safety_car")),
            # own car: lap data
            "own_car.last_lap_time_ms": FieldSpec(
                LAP_DATA_CH, lap(lambda c: int(c.last_lap_time_ms) or None), min_val=0
            ),
            "own_car.current_lap_time_ms": FieldSpec(LAP_DATA_CH, lap(attrgetter("current_lap_time_ms")), min_val=0),
            "own_car.sector1_time_ms": FieldSpec(LAP_DATA_CH, sector_ms(1), min_val=0),
            "own_car.sector2_time_ms": FieldSpec(LAP_DATA_CH, sector_ms(2), min_val=0),
            "own_car.lap_distance_m": FieldSpec(
                LAP_DATA_CH, lap(attrgetter("lap_distance")), min_val=-500.0, max_val=30000.0
            ),
            "own_car.position": FieldSpec(
                LAP_DATA_CH, lap(attrgetter("car_position")), min_val=1, max_val=self.max_cars
            ),
            "own_car.current_lap": FieldSpec(LAP_DATA_CH, lap(attrgetter("current_lap_num")), min_val=1, max_val=200),
            "own_car.in_pits": FieldSpec(LAP_DATA_CH, lap(lambda c: int(c.pit_status) > 0)),
            "own_car.sector": FieldSpec(LAP_DATA_CH, lap(lambda c: int(c.sector) + 1), min_val=1, max_val=3),
            "own_car.current_lap_invalid": FieldSpec(LAP_DATA_CH, lap(lambda c: int(c.current_lap_invalid) > 0)),
            # own car: telemetry
            "own_car.speed_kph": FieldSpec(TELEMETRY, tel("speed"), transform=float, min_val=0.0, max_val=450.0),
            "own_car.gear": FieldSpec(TELEMETRY, tel("gear"), min_val=-1, max_val=8),
            "own_car.world_x": FieldSpec(MOTION, player(MOTION, lambda c: round(float(c.world_x), 1))),
            "own_car.world_z": FieldSpec(MOTION, player(MOTION, lambda c: round(float(c.world_z), 1))),
            "own_car.throttle_pct": FieldSpec(TELEMETRY, tel("throttle"), transform=lambda v: round(float(v) * 100.0, 1), min_val=0.0, max_val=100.0),
            "own_car.brake_pct": FieldSpec(TELEMETRY, tel("brake"), transform=lambda v: round(float(v) * 100.0, 1), min_val=0.0, max_val=100.0),
            "own_car.steer_pct": FieldSpec(TELEMETRY, tel("steer"), transform=lambda v: round(float(v) * 100.0, 1), min_val=-100.0, max_val=100.0),
            "own_car.rpm": FieldSpec(TELEMETRY, tel("engine_rpm"), min_val=0, max_val=20000),
            "own_car.drs_active": FieldSpec(TELEMETRY, lambda p, c: bool(drs(p, c))),
            # driver aids and settings: car status
            "own_car.tc_level": FieldSpec(STATUS, status("traction_control"), min_val=0, max_val=2),
            "own_car.abs_level": FieldSpec(STATUS, status("anti_lock_brakes"), min_val=0, max_val=1),
            "own_car.engine_map": FieldSpec(
                STATUS, status(lambda c: _FUEL_MIX_NAMES.get(int(c.fuel_mix), f"mix_{c.fuel_mix}"))
            ),
            "own_car.brake_bias_pct": FieldSpec(
                STATUS, status("front_brake_bias"), transform=float, min_val=30.0, max_val=80.0
            ),
            "own_car.pit_limiter": FieldSpec(STATUS, status(lambda c: bool(c.pit_limiter_status))),
            "own_car.drs_allowed": FieldSpec(STATUS, status(lambda c: bool(c.drs_allowed))),
            # fuel and tyres: car status
            "fuel.fuel_in_tank_kg": FieldSpec(
                STATUS, status("fuel_in_tank"), transform=float, min_val=0.0, max_val=200.0
            ),
            "fuel.fuel_capacity_kg": FieldSpec(
                STATUS, status("fuel_capacity"), transform=float, min_val=0.0, max_val=200.0
            ),
            "tyres.compound": FieldSpec(
                STATUS,
                status(lambda c: _ACTUAL_COMPOUNDS.get(int(c.actual_tyre_compound), f"C_{c.actual_tyre_compound}")),
            ),
            "tyres.visual_compound": FieldSpec(
                STATUS,
                status(lambda c: _VISUAL_COMPOUNDS.get(int(c.visual_tyre_compound), f"vis_{c.visual_tyre_compound}")),
            ),
            "tyres.age_laps": FieldSpec(STATUS, status("tyres_age_laps"), min_val=0, max_val=200),
            # ERS: car status
            "own_car.ers_deploy_mode": FieldSpec(
                STATUS, status(lambda c: ers_modes.get(int(c.ers_deploy_mode), "none"))
            ),
            "own_car.ers_store_energy_j": FieldSpec(
                STATUS, status("ers_store_energy"), transform=float, min_val=0.0, max_val=10_000_000.0
            ),
            "own_car.ers_max_store_energy_j": FieldSpec(STATUS, lambda _p, _c: max_store_j),
            "own_car.ers_harvested_mguk_j": FieldSpec(STATUS, status("ers_harvested_this_lap_mguk"), **ers_j),
            "own_car.ers_harvested_mguh_j": FieldSpec(STATUS, status("ers_harvested_this_lap_mguh"), **ers_j),
            "own_car.ers_deployed_this_lap_j": FieldSpec(STATUS, status("ers_deployed_this_lap"), **ers_j),
            "own_car.ers_max_deploy_per_lap_j": FieldSpec(STATUS, lambda _p, _c: max_deploy_j),
            # car damage
            "own_car.wing_damage_fl_pct": FieldSpec(
                DAMAGE, damage("front_left_wing_damage"), transform=float, min_val=0.0, max_val=100.0
            ),
            "own_car.wing_damage_fr_pct": FieldSpec(
                DAMAGE, damage("front_right_wing_damage"), transform=float, min_val=0.0, max_val=100.0
            ),
            "own_car.aero_damage_pct": FieldSpec(
                DAMAGE, player(DAMAGE, _aero_damage), transform=float, min_val=0.0, max_val=100.0
            ),
            "own_car.engine_damage_pct": FieldSpec(
                DAMAGE, damage("engine_damage"), transform=float, min_val=0.0, max_val=100.0
            ),
        }
        if "ers_harvest_limit_per_lap" in self.car_status.type._fields:
            field_map["own_car.ers_harvest_limit_per_lap_j"] = FieldSpec(
                STATUS, status("ers_harvest_limit_per_lap"), **ers_j
            )
        for w in F1_WHEELS:
            field_map |= {
                f"tyres.{w}.surface_temp_c": FieldSpec(
                    TELEMETRY, tel(f"surface_temp_{w}"), transform=float, min_val=-20.0, max_val=220.0
                ),
                f"tyres.{w}.inner_temp_c": FieldSpec(
                    TELEMETRY, tel(f"inner_temp_{w}"), transform=float, min_val=-20.0, max_val=220.0
                ),
                f"tyres.{w}.pressure_psi": FieldSpec(
                    TELEMETRY, tel(f"pressure_{w}"), transform=float, min_val=10.0, max_val=40.0
                ),
                f"tyres.{w}.brake_temp_c": FieldSpec(
                    TELEMETRY, tel(f"brake_temp_{w}"), transform=float, min_val=-20.0, max_val=1500.0
                ),
                f"tyres.{w}.wear_pct": FieldSpec(
                    DAMAGE, damage(f"tyre_wear_{w}"), transform=float, min_val=0.0, max_val=100.0
                ),
            }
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
        from racing.sampler.games.f1.auto import f1_udp_buffer  # f1.py builds on this module

        return f1_udp_buffer(cfg)

    def describe_live(self, cfg: SamplerConfig) -> str:
        from racing.sampler.games.f1.auto import f1_udp_description  # f1.py builds on this module

        return f1_udp_description(cfg)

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
        raw = _motion_under_its_name(raw)
        self._packets.observe_events(raw)
        self._packets.observe_history(raw)
        return raw, self._packets


def _motion_under_its_name(raw: RawSnapshot) -> RawSnapshot:
    """An old recording's motion packet (``MOTION_UNNAMED``) decodes as ``MOTION``."""
    old = raw.slots.get(MOTION_UNNAMED)
    if old is None:
        return raw
    slots = {ch: slot for ch, slot in raw.slots.items() if ch != MOTION_UNNAMED}
    slots.setdefault(MOTION, replace(old, channel=MOTION))
    return RawSnapshot(timestamp_s=raw.timestamp_s, slots=slots, events=raw.events)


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
    provides = ("flags.flag", "flags.sector_flags", "flags.marshal_zones", "flags.safety_car_ending")

    def apply(self, view: F1Packets, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        flags = frame.flags or FlagsState()
        zone_flags: list[FlagType] = []
        formation_lap = False
        sess = view.get(raw, "f1.session")
        if sess is not None:
            if sess.get("safety_car") not in (SafetyCarStatus.FULL, SafetyCarStatus.VIRTUAL):
                view.safety_car_ending = False
            zones = sess["marshal_zones"]
            # Formation lap, or the session's first packets before marshal zones exist (the
            # formation status arrives ~1 s after the player's formation yellow).
            formation_lap = sess.get("safety_car") == SafetyCarStatus.FORMATION or not zones
            zone_flags = [flag for _start, flag in zones]
            flags.sector_flags = _zone_sector_flags(zones)
            flags.marshal_zones = [MarshalZone(start_frac=round(float(start), 4), flag=flag) for start, flag in zones]

        car = view.player(raw, "f1.car_status")
        fia_flag = _ZONE_FLAGS.get(int(car.vehicle_fia_flags), FlagType.NONE) if car is not None else FlagType.NONE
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
        flags.safety_car_ending = view.safety_car_ending
        frame.flags = flags


class StandingsOverride(FrameOverride[F1Packets]):
    """Every classified car from lap data, with names and visual compounds."""

    channels = frozenset({"f1.lap_data", "f1.participants", "f1.car_status", HISTORY, HISTORY_UNNAMED})
    provides = ("standings.player_car_index", "standings.entries")

    def apply(self, view: F1Packets, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        lap_parsed = view.get(raw, "f1.lap_data")
        if lap_parsed is None:
            return
        participants = view.get(raw, "f1.participants")
        names: dict[int, str] = participants["names"] if participants is not None else {}
        status = view.get(raw, "f1.car_status")
        compounds = {
            idx: _VISUAL_COMPOUNDS.get(int(car.visual_tyre_compound), f"compound_{car.visual_tyre_compound}")
            for idx, car in enumerate(status["cars"])
        } if status is not None else {}

        entries: list[DriverStanding] = []
        for idx, car in enumerate(lap_parsed["cars"]):
            pos = int(car.car_position)
            result_status = int(car.result_status)
            if pos <= 0 or result_status in (0, 1):
                continue
            raw_sec = int(car.sector)
            bests = view.bests.get(idx)
            entries.append(
                DriverStanding(
                    car_index=idx,
                    driver_name=names.get(idx) or f"Car {idx}",
                    position=pos,
                    current_lap=int(car.current_lap_num),
                    lap_distance_m=float(car.lap_distance),
                    last_lap_ms=int(car.last_lap_time_ms) or None,
                    best_lap_ms=bests.best_lap_ms if bests else None,
                    gap_to_leader_s=(
                        ms_to_s(_combine_ms(car.delta_to_race_leader_ms_part, car.delta_to_race_leader_minutes_part))
                        if pos > 1
                        else 0.0
                    ),
                    gap_to_car_ahead_s=(
                        ms_to_s(_combine_ms(car.delta_to_car_in_front_ms_part, car.delta_to_car_in_front_minutes_part))
                        if pos > 1
                        else None  # the leader has no car ahead, as in the other games
                    ),
                    in_pits=int(car.pit_status) > 0,
                    tyre_compound=compounds.get(idx),
                    pit_stops=int(car.num_pit_stops),
                    sector=(raw_sec + 1) if 0 <= raw_sec <= 2 else None,
                    best_sectors_ms=bests.best_sectors_ms if bests else None,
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
        raw_mfd = float(car.fuel_remaining_laps)
        if not (-20.0 <= raw_mfd <= 200.0):
            return
        sess = frame.session
        if sess is None:
            return

        fuel = frame.fuel or FuelState()
        if sess.session_type == SessionType.RACE and sess.total_laps is not None and sess.total_laps > 0:
            fuel.fuel_margin_laps = raw_mfd
            lap_car = view.player(raw, "f1.lap_data")
            player_finished = lap_car is not None and int(lap_car.result_status) >= 3
            curr_lap = frame.own_car.current_lap if frame.own_car is not None else None
            if curr_lap is not None:
                fraction = lap_fraction(frame.own_car.lap_distance_m, sess.track_length_m)
                laps_left = 0.0 if player_finished else race_laps_remaining(sess.total_laps, curr_lap, fraction)
                fuel.fuel_remaining_laps = round(max(0.0, laps_left + raw_mfd), 4)
        else:
            fuel.fuel_margin_laps = None
            fuel.fuel_remaining_laps = max(0.0, raw_mfd)
        frame.fuel = fuel


F1_25_SPEC = F125Spec()
