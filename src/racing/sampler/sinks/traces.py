"""TraceSink: a compact, faster trace of the player's driving for lap comparison.

Samples hold whole domain snapshots twice a second; pedal inputs change far faster, so this
sink writes a narrow row (distance, speed, pedals, steering, gear, ERS, a status bitmask, world position)
ten times a second. Rows after a rewind (F1 flashback) are deleted like samples.
"""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame, FlagType, SafetyCarStatus
from racing.sampler.context import FrameContext
from racing.sampler.sinks.base import Sink, WriteBatch

# Status bits (also documented in migrations/005_traces.sql and read by the GUI).
DRS_OPEN = 1
IN_PITS = 2
YELLOW = 4
SAFETY_CAR = 8
OVERTAKE = 16

_YELLOWS = {FlagType.YELLOW, FlagType.DOUBLE_YELLOW}

INSERT_TRACE = """
    INSERT INTO traces (session_id, lap_number, recorded_at, game_time_s, lap_distance_m, speed_kph,
                        throttle_pct, brake_pct, gear, ers_store_pct, ers_deployed_j, ers_mode, status,
                        world_x, world_z, steer_pct)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def status_bits(frame: CanonicalFrame) -> int:
    car, flags = frame.own_car, frame.flags
    bits = 0
    if car is not None:
        bits |= DRS_OPEN if car.drs_active else 0
        bits |= IN_PITS if car.in_pits or car.pit_limiter else 0
        # F1 26's Overtake Mode, or the overtake (boost) ERS deploy mode.
        bits |= OVERTAKE if car.overtake_active or car.ers_deploy_mode == "overtake" else 0
    if flags is not None:
        bits |= YELLOW if flags.flag in _YELLOWS or any(f in _YELLOWS for f in flags.sector_flags) else 0
        bits |= SAFETY_CAR if flags.safety_car in (SafetyCarStatus.FULL, SafetyCarStatus.VIRTUAL) else 0
    return bits


class TraceSink(Sink):
    def __init__(self, min_interval_s: float = 0.1) -> None:
        self.min_interval_s = float(min_interval_s)
        self._last_ts: float | None = None

    def on_frame(self, frame: CanonicalFrame, ctx: FrameContext, batch: WriteBatch) -> None:
        if ctx.session_id is None:
            return
        if ctx.session_changed or ctx.rewound:
            self._last_ts = None
            if ctx.rewound and ctx.rewind_to_game_time_s is not None:
                batch.add("DELETE FROM traces WHERE session_id = ? AND game_time_s > ?",
                          (ctx.session_id, ctx.rewind_to_game_time_s))
        car = frame.own_car
        # 10 % slack: tick jitter (and float drift) must not skip every other row at 20 Hz.
        if car is None or (self._last_ts is not None and frame.timestamp_s - self._last_ts < self.min_interval_s * 0.9):
            return
        self._last_ts = frame.timestamp_s
        store = (car.ers_store_energy_j / car.ers_max_store_energy_j * 100.0
                 if car.ers_store_energy_j is not None and car.ers_max_store_energy_j else None)
        batch.add(INSERT_TRACE, (
            ctx.session_id, car.current_lap, frame.timestamp_s, frame.game_time_s, car.lap_distance_m,
            car.speed_kph, car.throttle_pct, car.brake_pct, car.gear, store, car.ers_deployed_this_lap_j,
            car.ers_deploy_mode, status_bits(frame), car.world_x, car.world_z, car.steer_pct,
        ))
