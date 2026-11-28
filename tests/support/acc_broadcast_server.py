"""Encoders for the messages ACC sends (registration result, realtime and car updates, ...).

The sampler only decodes these; tests encode them to stand in for the game.
"""

from __future__ import annotations

from racing.sampler.protocols.acc_broadcast import (
    BroadcastEvent,
    CarUpdate,
    EntryList,
    EntryListCar,
    Inbound,
    LapInfo,
    MessageWriter,
    RealtimeUpdate,
    RegistrationResult,
    TrackData,
)


def encode_registration_result(msg: RegistrationResult) -> bytes:
    return (
        MessageWriter()
        .u8(Inbound.REGISTRATION_RESULT)
        .i32(msg.connection_id)
        .u8(1 if msg.success else 0)
        .u8(0 if msg.readonly else 1)
        .string(msg.error)
        .bytes()
    )


def encode_realtime_update(msg: RealtimeUpdate) -> bytes:
    w = (
        MessageWriter()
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
        MessageWriter()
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
    w = MessageWriter().u8(Inbound.ENTRY_LIST).i32(msg.connection_id).u16(len(msg.car_indices))
    for idx in msg.car_indices:
        w.u16(idx)
    return w.bytes()


def encode_entry_list_car(msg: EntryListCar) -> bytes:
    w = (
        MessageWriter()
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
        MessageWriter()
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
        MessageWriter()
        .u8(Inbound.BROADCASTING_EVENT)
        .u8(msg.type)
        .string(msg.message)
        .i32(msg.time_ms)
        .i32(msg.car_index)
        .bytes()
    )


def empty_lap(car_index: int = 0) -> LapInfo:
    return LapInfo(None, car_index, 0, (), False, True, False, False)
