"""Test helpers moved from test_phase4_acc_broadcast.py."""

from __future__ import annotations

from pathlib import Path

from racing.sampler.buffers.base import RawEvent, RawSlot, RawSnapshot, TelemetryBuffer
from racing.sampler.buffers.replay import RecordingWriter
from racing.sampler.decoders.maps.ac_structs import AccGraphics
from racing.sampler.decoders.maps.acc import ACC_SPEC
from racing.sampler.protocols import acc_broadcast as bc
from tests.support import acc_broadcast_server as srv
from tests.support.acc import acc_graphics, acc_physics, acc_static
from tests.support.decode import DecodeDriver

PLAYER, RIVAL, BACKMARKER = 5, 7, 9


TRACK_M = 3900


def lap(ms: int | None = None, *, car: int = 0, invalid: bool = False, splits=()) -> bc.LapInfo:
    return bc.LapInfo(ms, car, 0, tuple(splits), invalid, not invalid, False, False)


def car_update(
    idx: int,
    *,
    position: int,
    laps: int,
    spline: float,
    location: int = bc.CarLocation.TRACK,
    best: int | None = None,
    last: int | None = None,
    last_invalid: bool = False,
    current_invalid: bool = False,
) -> bytes:
    return srv.encode_car_update(
        bc.CarUpdate(
            car_index=idx,
            driver_index=0,
            driver_count=1,
            gear=3,
            world_x=1.0,
            world_y=2.0,
            yaw=0.5,
            location=location,
            speed_kmh=180,
            position=position,
            cup_position=position,
            track_position=position,
            spline_position=spline,
            laps=laps,
            delta_ms=0,
            best_session_lap=lap(best, car=idx),
            last_lap=lap(last, car=idx, invalid=last_invalid),
            current_lap=lap(1000, car=idx, invalid=current_invalid),
        )
    )


def entry_car(idx: int, first: str, last: str, short: str = "") -> bytes:
    return srv.encode_entry_list_car(
        bc.EntryListCar(
            car_index=idx,
            car_model=35,
            team_name="Team",
            race_number=idx,
            cup_category=0,
            current_driver_index=0,
            nationality=0,
            drivers=(bc.DriverInfo(first, last, short, 0, 0),),
        )
    )


def realtime(session_index: int = 0, session_type: int = 10, focused: int = PLAYER) -> bytes:
    return srv.encode_realtime_update(
        bc.RealtimeUpdate(
            event_index=0,
            session_index=session_index,
            session_type=session_type,
            phase=5,
            session_time_ms=1000.0,
            session_end_time_ms=600000.0,
            focused_car_index=focused,
            active_camera_set="Drivable",
            active_camera="Cockpit",
            hud_page="Basic HUD",
            replay_playing=False,
            time_of_day_ms=43200000.0,
            ambient_temp_c=22,
            track_temp_c=30,
            clouds=0.2,
            rain_level=0.0,
            wetness=0.0,
            best_session_lap=lap(None),
        )
    )


def track(meters: int = TRACK_M) -> bytes:
    return srv.encode_track_data(bc.TrackData(1, "brands_hatch", 7, meters))


def entry_list(*cars: int) -> bytes:
    return srv.encode_entry_list(bc.EntryList(1, tuple(cars)))


def graphics_with_player(player: int = PLAYER, **kwargs) -> bytes:
    g = AccGraphics.from_buffer_copy(acc_graphics(**kwargs))
    g.playerCarID = player
    return bytes(g)


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.closed = False

    def sendto(self, data: bytes, _address) -> int:
        self.sent.append(data)
        return len(data)

    def recvfrom(self, _bufsize: int):
        raise TimeoutError

    def settimeout(self, _value) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


class StaticBuffer(TelemetryBuffer):
    def __init__(self, slots: dict[str, bytes], *, fail: bool = False, ts: float = 1.0) -> None:
        self._slots = {ch: RawSlot(ch, d, ts, 1) for ch, d in slots.items()}
        self.fail = fail
        self.ts = ts
        self.opened = self.closed = False
        self.events = [RawEvent("udp.event", b"x", ts, 1)]

    def open(self) -> None:
        if self.fail:
            raise OSError("boom")
        self.opened = True

    def snapshot(self) -> RawSnapshot:
        events, self.events = tuple(self.events), []
        return RawSnapshot(self.ts, dict(self._slots), events)

    def drain_events(self) -> list[RawEvent]:
        return []

    def close(self) -> None:
        self.closed = True


def _udp(**cars: bytes) -> dict[str, bytes]:
    return {f"udp__car__{k}": v for k, v in cars.items()}


def _write_composite_race(path: Path) -> None:
    """3 laps of 100 s. RIVAL leads by 2 s, BACKMARKER is 5 s behind. Player's lap 2 is invalid."""

    def progress(t: float, delay: float) -> tuple[int, float]:
        p = max(0.0, (t - delay) / 100.0)
        return int(p), p - int(p)

    with RecordingWriter(path, game_id="acc", transport="composite") as w:
        seq = 0

        def put(ch: str, data: bytes, ts: float) -> None:
            nonlocal seq
            seq += 1
            w.write_slot(ch, data, ts, seq)

        put("static", acc_static(), 0.0)
        put("udp.registration", srv.encode_registration_result(bc.RegistrationResult(1, True, False, "")), 0.0)
        put("udp.track", track(), 0.05)
        put("udp.entry_list", entry_list(PLAYER, RIVAL, BACKMARKER), 0.05)
        for idx, (first, last) in ((PLAYER, ("Max", "Driver")), (RIVAL, ("Ana", "Silva")),
                                   (BACKMARKER, ("Ben", "Back"))):
            put(f"udp.entry.{idx}", entry_car(idx, first, last), 0.05)
        for i in range(1, 1222):
            ts = i * 0.25
            put("udp.realtime", realtime(), ts)
            for idx, delay, pos in ((RIVAL, -2.0, 1), (PLAYER, 0.0, 2), (BACKMARKER, 5.0, 3)):
                laps, spline = progress(ts, delay)
                invalid = idx == PLAYER and laps == 1 and spline >= 0.5
                put(
                    f"udp.car.{idx}",
                    car_update(idx, position=pos, laps=laps, spline=spline,
                               last=100000 if laps else None, best=100000 if laps else None,
                               current_invalid=invalid, last_invalid=idx == PLAYER and laps == 2),
                    ts,
                )
            if i % 2 == 0:
                laps, spline = progress(ts, 0.0)
                put("physics", acc_physics(packet_id=1000 + i, fuel_l=60.0 - ts * 0.01), ts)
                put(
                    "graphics",
                    graphics_with_player(
                        packet_id=i,
                        completed_laps=laps,
                        cur_ms=int(spline * 100000),
                        last_ms=100000 if laps else 2147483647,
                        best_ms=100000 if laps else 2147483647,
                        sector=min(2, int(spline * 3)),
                        distance=ts * 39.0,
                        position=2,
                    ),
                    ts,
                )


def decode_acc_broadcast(broadcast: bool = True) -> DecodeDriver:
    return DecodeDriver(ACC_SPEC.with_broadcast(broadcast).build_decoder())
