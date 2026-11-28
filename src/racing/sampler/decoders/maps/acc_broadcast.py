"""ACC broadcasting API (UDP) wire format: parsers for inbound messages, encoders for outbound.

Layout follows the Kunos broadcasting SDK (protocol version 4), cross-checked against two
community implementations. Little-endian; strings are a u16 byte length plus UTF-8 bytes.

The game must have broadcasting enabled in
``Documents/Assetto Corsa Competizione/Config/broadcasting.json`` (``updListenerPort`` > 0).
"""

from __future__ import annotations

import json
import os
import struct
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

from racing.common.units import INT32_MAX

PROTOCOL_VERSION = 4


class Outbound(IntEnum):
    REGISTER = 1
    UNREGISTER = 9
    REQUEST_ENTRY_LIST = 10
    REQUEST_TRACK_DATA = 11


class Inbound(IntEnum):
    REGISTRATION_RESULT = 1
    REALTIME_UPDATE = 2
    REALTIME_CAR_UPDATE = 3
    ENTRY_LIST = 4
    TRACK_DATA = 5
    ENTRY_LIST_CAR = 6
    BROADCASTING_EVENT = 7


class CarLocation(IntEnum):
    NONE = 0
    TRACK = 1
    PITLANE = 2
    PIT_ENTRY = 3
    PIT_EXIT = 4


PIT_LOCATIONS = frozenset({CarLocation.PITLANE, CarLocation.PIT_ENTRY, CarLocation.PIT_EXIT})

BROADCAST_EVENT_NAMES = {
    0: "none",
    1: "green_flag",
    2: "session_over",
    3: "penalty_message",
    4: "accident",
    5: "lap_completed",
    6: "best_session_lap",
    7: "best_personal_lap",
}


class BroadcastParseError(ValueError):
    """Raised for truncated or malformed broadcasting datagrams."""


# --------------------------------------------------------------------------------------
# Message types
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LapInfo:
    lap_time_ms: int | None
    car_index: int
    driver_index: int
    splits_ms: tuple[int | None, ...]
    is_invalid: bool
    is_valid_for_best: bool
    is_outlap: bool
    is_inlap: bool


@dataclass(frozen=True)
class RegistrationResult:
    connection_id: int
    success: bool
    readonly: bool
    error: str


@dataclass(frozen=True)
class RealtimeUpdate:
    event_index: int
    session_index: int
    session_type: int
    phase: int
    session_time_ms: float
    session_end_time_ms: float
    focused_car_index: int
    active_camera_set: str
    active_camera: str
    hud_page: str
    replay_playing: bool
    time_of_day_ms: float
    ambient_temp_c: int
    track_temp_c: int
    clouds: float
    rain_level: float
    wetness: float
    best_session_lap: LapInfo


@dataclass(frozen=True)
class CarUpdate:
    car_index: int
    driver_index: int
    driver_count: int
    gear: int
    world_x: float
    world_y: float
    yaw: float
    location: int
    speed_kmh: int
    position: int
    cup_position: int
    track_position: int
    spline_position: float
    laps: int
    delta_ms: int
    best_session_lap: LapInfo
    last_lap: LapInfo
    current_lap: LapInfo

    @property
    def in_pits(self) -> bool:
        return self.location in PIT_LOCATIONS


@dataclass(frozen=True)
class EntryList:
    connection_id: int
    car_indices: tuple[int, ...]


@dataclass(frozen=True)
class DriverInfo:
    first_name: str
    last_name: str
    short_name: str
    category: int
    nationality: int

    @property
    def display_name(self) -> str | None:
        full = f"{self.first_name} {self.last_name}".strip()
        return full or self.short_name.strip() or None


@dataclass(frozen=True)
class EntryListCar:
    car_index: int
    car_model: int
    team_name: str
    race_number: int
    cup_category: int
    current_driver_index: int
    nationality: int
    drivers: tuple[DriverInfo, ...]

    @property
    def current_driver(self) -> DriverInfo | None:
        if 0 <= self.current_driver_index < len(self.drivers):
            return self.drivers[self.current_driver_index]
        return self.drivers[0] if self.drivers else None


@dataclass(frozen=True)
class TrackData:
    connection_id: int
    track_name: str
    track_id: int
    track_meters: int


@dataclass(frozen=True)
class BroadcastEvent:
    type: int
    message: str
    time_ms: int
    car_index: int

    @property
    def name(self) -> str:
        return BROADCAST_EVENT_NAMES.get(self.type, f"unknown_{self.type}")


Message = (
    RegistrationResult
    | RealtimeUpdate
    | CarUpdate
    | EntryList
    | EntryListCar
    | TrackData
    | BroadcastEvent
)


# --------------------------------------------------------------------------------------
# Reader / writer
# --------------------------------------------------------------------------------------


class _Reader:
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data = data
        self.pos = pos

    def _take(self, fmt: struct.Struct):
        try:
            (value,) = fmt.unpack_from(self.data, self.pos)
        except struct.error as exc:
            raise BroadcastParseError(f"truncated at byte {self.pos}") from exc
        self.pos += fmt.size
        return value

    def u8(self) -> int:
        return self._take(_U8)

    def i8(self) -> int:
        return self._take(_I8)

    def u16(self) -> int:
        return self._take(_U16)

    def i32(self) -> int:
        return self._take(_I32)

    def f32(self) -> float:
        return self._take(_F32)

    def string(self) -> str:
        length = self.u16()
        end = self.pos + length
        if end > len(self.data):
            raise BroadcastParseError(f"string of {length} bytes truncated at byte {self.pos}")
        raw = self.data[self.pos : end]
        self.pos = end
        return raw.decode("utf-8", errors="replace")

    def lap(self) -> LapInfo:
        lap_ms = self.i32()
        car = self.u16()
        driver = self.u16()
        count = self.u8()
        splits = tuple(_time_or_none(self.i32()) for _ in range(count))
        return LapInfo(
            lap_time_ms=_time_or_none(lap_ms),
            car_index=car,
            driver_index=driver,
            splits_ms=splits,
            is_invalid=self.u8() > 0,
            is_valid_for_best=self.u8() > 0,
            is_outlap=self.u8() > 0,
            is_inlap=self.u8() > 0,
        )


_U8 = struct.Struct("<B")
_I8 = struct.Struct("<b")
_U16 = struct.Struct("<H")
_I32 = struct.Struct("<i")
_F32 = struct.Struct("<f")


def _time_or_none(value: int) -> int | None:
    return None if value == INT32_MAX or value < 0 else value


class _Writer:
    def __init__(self) -> None:
        self.parts: list[bytes] = []

    def u8(self, v: int) -> _Writer:
        self.parts.append(_U8.pack(v & 0xFF))
        return self

    def i8(self, v: int) -> _Writer:
        self.parts.append(_I8.pack(v))
        return self

    def u16(self, v: int) -> _Writer:
        self.parts.append(_U16.pack(v))
        return self

    def i32(self, v: int) -> _Writer:
        self.parts.append(_I32.pack(v))
        return self

    def f32(self, v: float) -> _Writer:
        self.parts.append(_F32.pack(v))
        return self

    def string(self, s: str) -> _Writer:
        raw = s.encode("utf-8")
        self.u16(len(raw))
        self.parts.append(raw)
        return self

    def lap(self, lap: LapInfo) -> _Writer:
        self.i32(INT32_MAX if lap.lap_time_ms is None else lap.lap_time_ms)
        self.u16(lap.car_index).u16(lap.driver_index).u8(len(lap.splits_ms))
        for split in lap.splits_ms:
            self.i32(INT32_MAX if split is None else split)
        for flag in (lap.is_invalid, lap.is_valid_for_best, lap.is_outlap, lap.is_inlap):
            self.u8(1 if flag else 0)
        return self

    def bytes(self) -> bytes:
        return b"".join(self.parts)


# --------------------------------------------------------------------------------------
# Inbound parsing
# --------------------------------------------------------------------------------------


def message_type(data: bytes) -> int | None:
    """Return the first-byte message type, or None for an empty datagram."""
    return data[0] if data else None


def parse_registration_result(r: _Reader) -> RegistrationResult:
    return RegistrationResult(
        connection_id=r.i32(),
        success=r.u8() > 0,
        readonly=r.u8() == 0,
        error=r.string(),
    )


def parse_realtime_update(r: _Reader) -> RealtimeUpdate:
    event_index = r.u16()
    session_index = r.u16()
    session_type = r.u8()
    phase = r.u8()
    session_time = r.f32()
    session_end = r.f32()
    focused = r.i32()
    cam_set = r.string()
    cam = r.string()
    hud = r.string()
    replay = r.u8() > 0
    if replay:
        r.f32()  # replay session time
        r.f32()  # replay remaining time
    return RealtimeUpdate(
        event_index=event_index,
        session_index=session_index,
        session_type=session_type,
        phase=phase,
        session_time_ms=session_time,
        session_end_time_ms=session_end,
        focused_car_index=focused,
        active_camera_set=cam_set,
        active_camera=cam,
        hud_page=hud,
        replay_playing=replay,
        time_of_day_ms=r.f32(),
        ambient_temp_c=r.i8(),
        track_temp_c=r.i8(),
        clouds=r.u8() / 10.0,
        rain_level=r.u8() / 10.0,
        wetness=r.u8() / 10.0,
        best_session_lap=r.lap(),
    )


def parse_car_update(r: _Reader) -> CarUpdate:
    return CarUpdate(
        car_index=r.u16(),
        driver_index=r.u16(),
        driver_count=r.u8(),
        gear=r.u8() - 2,  # Kunos SDK: raw - 2 makes R = -1, N = 0
        world_x=r.f32(),
        world_y=r.f32(),
        yaw=r.f32(),
        location=r.u8(),
        speed_kmh=r.u16(),
        position=r.u16(),
        cup_position=r.u16(),
        track_position=r.u16(),
        spline_position=r.f32(),
        laps=r.u16(),
        delta_ms=r.i32(),
        best_session_lap=r.lap(),
        last_lap=r.lap(),
        current_lap=r.lap(),
    )


def parse_entry_list(r: _Reader) -> EntryList:
    connection_id = r.i32()
    count = r.u16()
    return EntryList(connection_id=connection_id, car_indices=tuple(r.u16() for _ in range(count)))


def parse_entry_list_car(r: _Reader) -> EntryListCar:
    car_index = r.u16()
    model = r.u8()
    team = r.string()
    race_number = r.i32()
    cup = r.u8()
    current_driver = r.u8()
    nationality = r.u16()
    count = r.u8()
    drivers = tuple(
        DriverInfo(
            first_name=r.string(),
            last_name=r.string(),
            short_name=r.string(),
            category=r.u8(),
            nationality=r.u16(),
        )
        for _ in range(count)
    )
    return EntryListCar(
        car_index=car_index,
        car_model=model,
        team_name=team,
        race_number=race_number,
        cup_category=cup,
        current_driver_index=current_driver,
        nationality=nationality,
        drivers=drivers,
    )


def parse_track_data(r: _Reader) -> TrackData:
    # Camera sets and HUD pages follow; they are not needed.
    return TrackData(connection_id=r.i32(), track_name=r.string(), track_id=r.i32(), track_meters=r.i32())


def parse_broadcast_event(r: _Reader) -> BroadcastEvent:
    return BroadcastEvent(type=r.u8(), message=r.string(), time_ms=r.i32(), car_index=r.i32())


_PARSERS = {
    Inbound.REGISTRATION_RESULT: parse_registration_result,
    Inbound.REALTIME_UPDATE: parse_realtime_update,
    Inbound.REALTIME_CAR_UPDATE: parse_car_update,
    Inbound.ENTRY_LIST: parse_entry_list,
    Inbound.TRACK_DATA: parse_track_data,
    Inbound.ENTRY_LIST_CAR: parse_entry_list_car,
    Inbound.BROADCASTING_EVENT: parse_broadcast_event,
}


def parse_message(data: bytes) -> Message:
    """Parse one inbound datagram. Raises BroadcastParseError for unknown or truncated data."""
    kind = message_type(data)
    if kind is None:
        raise BroadcastParseError("empty datagram")
    try:
        parser = _PARSERS[Inbound(kind)]
    except (ValueError, KeyError) as exc:
        raise BroadcastParseError(f"unknown message type {kind}") from exc
    return parser(_Reader(data, 1))


# --------------------------------------------------------------------------------------
# Outbound encoding
# --------------------------------------------------------------------------------------


def encode_register(
    display_name: str, connection_password: str, update_interval_ms: int, command_password: str = ""
) -> bytes:
    return (
        _Writer()
        .u8(Outbound.REGISTER)
        .u8(PROTOCOL_VERSION)
        .string(display_name)
        .string(connection_password)
        .i32(int(update_interval_ms))
        .string(command_password)
        .bytes()
    )


def encode_unregister(connection_id: int) -> bytes:
    return _Writer().u8(Outbound.UNREGISTER).i32(connection_id).bytes()


def encode_request_entry_list(connection_id: int) -> bytes:
    return _Writer().u8(Outbound.REQUEST_ENTRY_LIST).i32(connection_id).bytes()


def encode_request_track_data(connection_id: int) -> bytes:
    return _Writer().u8(Outbound.REQUEST_TRACK_DATA).i32(connection_id).bytes()


# --------------------------------------------------------------------------------------
# Inbound encoding (synthetic packets for tests and tooling)
# --------------------------------------------------------------------------------------


def encode_registration_result(msg: RegistrationResult) -> bytes:
    return (
        _Writer()
        .u8(Inbound.REGISTRATION_RESULT)
        .i32(msg.connection_id)
        .u8(1 if msg.success else 0)
        .u8(0 if msg.readonly else 1)
        .string(msg.error)
        .bytes()
    )


def encode_realtime_update(msg: RealtimeUpdate) -> bytes:
    w = (
        _Writer()
        .u8(Inbound.REALTIME_UPDATE)
        .u16(msg.event_index)
        .u16(msg.session_index)
        .u8(msg.session_type)
        .u8(msg.phase)
        .f32(msg.session_time_ms)
        .f32(msg.session_end_time_ms)
        .i32(msg.focused_car_index)
        .string(msg.active_camera_set)
        .string(msg.active_camera)
        .string(msg.hud_page)
        .u8(1 if msg.replay_playing else 0)
    )
    if msg.replay_playing:
        w.f32(0.0).f32(0.0)
    return (
        w.f32(msg.time_of_day_ms)
        .i8(msg.ambient_temp_c)
        .i8(msg.track_temp_c)
        .u8(round(msg.clouds * 10))
        .u8(round(msg.rain_level * 10))
        .u8(round(msg.wetness * 10))
        .lap(msg.best_session_lap)
        .bytes()
    )


def encode_car_update(msg: CarUpdate) -> bytes:
    return (
        _Writer()
        .u8(Inbound.REALTIME_CAR_UPDATE)
        .u16(msg.car_index)
        .u16(msg.driver_index)
        .u8(msg.driver_count)
        .u8(msg.gear + 2)
        .f32(msg.world_x)
        .f32(msg.world_y)
        .f32(msg.yaw)
        .u8(msg.location)
        .u16(msg.speed_kmh)
        .u16(msg.position)
        .u16(msg.cup_position)
        .u16(msg.track_position)
        .f32(msg.spline_position)
        .u16(msg.laps)
        .i32(msg.delta_ms)
        .lap(msg.best_session_lap)
        .lap(msg.last_lap)
        .lap(msg.current_lap)
        .bytes()
    )


def encode_entry_list(msg: EntryList) -> bytes:
    w = _Writer().u8(Inbound.ENTRY_LIST).i32(msg.connection_id).u16(len(msg.car_indices))
    for idx in msg.car_indices:
        w.u16(idx)
    return w.bytes()


def encode_entry_list_car(msg: EntryListCar) -> bytes:
    w = (
        _Writer()
        .u8(Inbound.ENTRY_LIST_CAR)
        .u16(msg.car_index)
        .u8(msg.car_model)
        .string(msg.team_name)
        .i32(msg.race_number)
        .u8(msg.cup_category)
        .u8(msg.current_driver_index)
        .u16(msg.nationality)
        .u8(len(msg.drivers))
    )
    for d in msg.drivers:
        w.string(d.first_name).string(d.last_name).string(d.short_name).u8(d.category).u16(d.nationality)
    return w.bytes()


def encode_track_data(msg: TrackData) -> bytes:
    return (
        _Writer()
        .u8(Inbound.TRACK_DATA)
        .i32(msg.connection_id)
        .string(msg.track_name)
        .i32(msg.track_id)
        .i32(msg.track_meters)
        .u8(0)  # camera sets
        .u8(0)  # hud pages
        .bytes()
    )


def encode_broadcast_event(msg: BroadcastEvent) -> bytes:
    return (
        _Writer()
        .u8(Inbound.BROADCASTING_EVENT)
        .u8(msg.type)
        .string(msg.message)
        .i32(msg.time_ms)
        .i32(msg.car_index)
        .bytes()
    )


def empty_lap(car_index: int = 0) -> LapInfo:
    return LapInfo(None, car_index, 0, (), False, True, False, False)


# --------------------------------------------------------------------------------------
# broadcasting.json
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BroadcastingSettings:
    port: int
    connection_password: str
    command_password: str
    path: Path | None


DEFAULT_BROADCASTING_PORT = 9000
DEFAULT_CONNECTION_PASSWORD = "asd"


def default_broadcasting_json() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / "Documents" / "Assetto Corsa Competizione" / "Config" / "broadcasting.json"


def read_broadcasting_json(path: Path | None = None) -> BroadcastingSettings | None:
    """Read ACC's broadcasting.json (usually UTF-16 LE). Returns None if missing or unreadable."""
    target = path or default_broadcasting_json()
    try:
        raw = target.read_bytes()
    except OSError:
        return None
    text = None
    for encoding in ("utf-16", "utf-8-sig"):
        try:
            text = raw.decode(encoding)
            json.loads(text)
            break
        except (UnicodeDecodeError, ValueError):
            text = None
    if text is None:
        return None
    data = json.loads(text)
    if not isinstance(data, dict):
        return None
    try:
        port = int(data.get("updListenerPort", 0))
    except (TypeError, ValueError):
        port = 0
    return BroadcastingSettings(
        port=port,
        connection_password=str(data.get("connectionPassword", "")),
        command_password=str(data.get("commandPassword", "")),
        path=target,
    )
