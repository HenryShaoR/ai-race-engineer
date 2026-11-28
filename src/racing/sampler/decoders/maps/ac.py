"""Assetto Corsa shared-memory field map and decoder (channels: physics, graphics, static).

AcSpec is parameterised (structs, enums, field map hooks) so AccSpec in acc.py can extend it.
Verified against AC 1.16.4 (sm 1.7). Notes from the recordings:
- graphics.status: 0 off, 1 replay, 2 live, 3 pause. Blocks hold garbage once the game quits,
  so physics/graphics are ignored unless status is live or paused.
- lap times use 0 or INT32_MAX for "no time"; sessionTimeLeft is negative in open practice.
- physics.gear: 0 = R, 1 = N, 2 = 1st (canonical: -1 = R, 0 = N, 1 = 1st).
- physics.tyreWear is percent remaining (100 = new); canonical wear_pct = 100 - tyreWear.
- shm has no session id, so session_uid is synthesised (see _SessionTracker).
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field, replace
import hashlib
from typing import Any, Callable, Mapping

from racing.common.canonical import (
    CanonicalFrame,
    FlagsState,
    FlagType,
    NativeEvent,
    OwnCarState,
    SessionState,
    SessionType,
)
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.buffers.shm import ShmBlockSpec
from racing.sampler.decoders.field_map import FieldMapDecoder, FieldSpec
from racing.sampler.decoders.maps.ac_standings import APP_CHANNEL, APP_NATIVE_FIELDS, build_app_override
from racing.sampler.decoders.maps.ac_structs import (
    AC_APP_BLOCK_NAME,
    AC_STRUCTS,
    AcAppBlock,
    parse_block,
    wstr,
)

FUEL_KG_PER_L = 0.75
INT32_MAX = 2147483647
CORNERS = ("fl", "fr", "rl", "rr")  # AC arrays are ordered FL, FR, RL, RR

STATUS_OFF, STATUS_REPLAY, STATUS_LIVE, STATUS_PAUSE = 0, 1, 2, 3
_LIVE_STATUSES = frozenset({STATUS_LIVE, STATUS_PAUSE})

SHM_BLOCK_NAMES: dict[str, str] = {
    "physics": "Local\\acpmf_physics",
    "graphics": "Local\\acpmf_graphics",
    "static": "Local\\acpmf_static",
}

AC_SESSION_TYPES: dict[int, SessionType] = {
    0: SessionType.PRACTICE,
    1: SessionType.QUALIFYING,
    2: SessionType.RACE,
    3: SessionType.PRACTICE,  # hotlap
    4: SessionType.PRACTICE,  # time attack
    5: SessionType.PRACTICE,  # drift
    6: SessionType.PRACTICE,  # drag
}

AC_FLAGS: dict[int, FlagType] = {
    0: FlagType.NONE,
    1: FlagType.BLUE,
    2: FlagType.YELLOW,
    3: FlagType.BLACK,
    # 4 (white) is ignored: depending on the Content Manager setting it means either last lap
    # or slow car ahead, so it cannot be announced reliably.
    4: FlagType.NONE,
    5: FlagType.CHEQUERED,
    6: FlagType.PENALTY,
}

Extractor = Callable[[bytes, Mapping[str, Any]], Any]
# (previous accepted graphics or None, current graphics, timestamp) -> native events
GraphicsEventFn = Callable[[Any, Any, float], list[NativeEvent]]


def lap_ms(value: int) -> int | None:
    """Return a lap/sector time in ms, or None for the 0 / INT32_MAX "no time" sentinels."""
    v = int(value)
    return v if 0 < v < INT32_MAX else None


def _cached(channel: str, struct_type: type[ctypes.Structure], payload: bytes, cache: Mapping[str, Any]) -> Any:
    cache_dict = cache if isinstance(cache, dict) else None
    key = f"ac.{channel}"
    if cache_dict is not None:
        entry = cache_dict.get(key)
        if entry is not None and entry[0] is payload:
            return entry[1]
    parsed = parse_block(struct_type, payload)
    if cache_dict is not None:
        cache_dict[key] = (payload, parsed)
    return parsed


class _SessionTracker:
    """Synthesises a stable session_uid per (track, car, session type, session index) run.

    A new uid starts when the key changes or a restart is detected (completedLaps decreasing or
    distanceTraveled dropping by more than 100 m). The start timestamp is part of the hash, so
    the same track/car on another day gets a different uid.
    """

    def __init__(self, game_id: str) -> None:
        self.game_id = game_id
        self.uid: str | None = None
        self._key: tuple[Any, ...] | None = None
        self._last_completed: int | None = None
        self._last_distance: float | None = None

    def update(self, key: tuple[Any, ...], completed_laps: int, distance_m: float, ts: float) -> str:
        restarted = self._key == key and (
            (self._last_completed is not None and completed_laps < self._last_completed)
            or (self._last_distance is not None and distance_m < self._last_distance - 100.0)
        )
        if self.uid is None or key != self._key or restarted:
            self._key = key
            raw = "|".join(str(k) for k in (self.game_id, *key, f"{ts:.3f}"))
            self.uid = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
        self._last_completed = completed_laps
        self._last_distance = distance_m
        return self.uid


@dataclass
class _DecoderState:
    session: _SessionTracker
    last_sector_index: int | None = None
    sector1_ms: int | None = None
    sector2_ms: int | None = None


class AcDecoder(FieldMapDecoder):
    """FieldMapDecoder that ignores blocks the game has not (or no longer) filled in.

    - physics/graphics are dropped unless graphics.status is live or paused (off and replay
      blocks hold stale or garbage data);
    - physics is dropped while all four tyre pressures are 0: ACC publishes an all-zero
      physics block before the car is loaded and while shutting down, and decoding it would
      pin fuel at 0 through the "fuel never rises outside the pits" sanity check;
    - a graphics update where the sector index wraps to 0 but completedLaps has not moved yet is
      held back (for at most ``lap_wrap_hold_s``). ACC resets the sector and lap timer one frame
      before it increments completedLaps and iLastTime, and that half-updated frame would look
      like a finished lap with a stale lap time.
    """

    lap_wrap_hold_s = 1.0

    def __init__(
        self,
        *,
        graphics_struct: type[ctypes.Structure],
        physics_struct: type[ctypes.Structure],
        graphics_event_fn: GraphicsEventFn | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._graphics_struct = graphics_struct
        self._physics_struct = physics_struct
        self._graphics_event_fn = graphics_event_fn
        self._event_graphics: RawSlot | None = None
        self._accepted_graphics: RawSlot | None = None
        self._hold_since: float | None = None

    def decode(self, raw: RawSnapshot) -> CanonicalFrame:
        graphics = raw.slots.get("graphics")
        live = graphics is not None and int(
            parse_block(self._graphics_struct, graphics.data).status
        ) in _LIVE_STATUSES
        physics = raw.slots.get("physics")
        physics_ready = physics is not None and any(
            p > 0.0 for p in parse_block(self._physics_struct, physics.data).wheelsPressure
        )
        keep = {"static"} | ({"graphics"} if live else set()) | ({"physics"} if live and physics_ready else set())
        # Second-source channels (ACC broadcasting udp.*, our AC app's "cars") are not affected
        # by the native blocks' status.
        slots = {
            ch: s for ch, s in raw.slots.items() if ch in keep or ch == APP_CHANNEL or ch.startswith("udp.")
        }
        if "graphics" in slots:
            slots["graphics"] = self._consistent_graphics(slots["graphics"], raw.timestamp_s)
        if slots != raw.slots:
            raw = RawSnapshot(timestamp_s=raw.timestamp_s, slots=slots, events=raw.events)
        frame = super().decode(raw)

        current = slots.get("graphics")
        if self._graphics_event_fn is not None and current is not None:
            prev = self._event_graphics
            if prev is None or prev.seq != current.seq:
                prev_g = parse_block(self._graphics_struct, prev.data) if prev is not None else None
                curr_g = parse_block(self._graphics_struct, current.data)
                frame.native_events.extend(self._graphics_event_fn(prev_g, curr_g, raw.timestamp_s))
                self._event_graphics = current
        return frame

    def _consistent_graphics(self, slot: RawSlot, ts: float) -> RawSlot:
        accepted = self._accepted_graphics
        if accepted is not None and accepted.seq != slot.seq:
            prev = parse_block(self._graphics_struct, accepted.data)
            curr = parse_block(self._graphics_struct, slot.data)
            wrapped_early = (
                int(prev.currentSectorIndex) > 0
                and int(curr.currentSectorIndex) == 0
                and int(curr.completedLaps) == int(prev.completedLaps)
                and int(curr.session) == int(prev.session)
            )
            if wrapped_early:
                if self._hold_since is None:
                    self._hold_since = ts
                if ts - self._hold_since < self.lap_wrap_hold_s:
                    return accepted
        self._hold_since = None
        self._accepted_graphics = slot
        return slot


@dataclass(frozen=True)
class AcSpec:
    """Field map and decoder factory for Assetto Corsa; subclassed by AccSpec."""

    game_id: str = "ac"
    structs: Mapping[str, type[ctypes.Structure]] = field(default_factory=lambda: dict(AC_STRUCTS))
    session_types: Mapping[int, SessionType] = field(default_factory=lambda: dict(AC_SESSION_TYPES))
    flags: Mapping[int, FlagType] = field(default_factory=lambda: dict(AC_FLAGS))
    # AC only: also read the AiRaceEngineer in-game app's block (channel "cars": other cars).
    app: bool = False

    def with_app(self, enabled: bool = True) -> AcSpec:
        return replace(self, app=enabled)

    # ------------------------------------------------------------------ extractors

    def p(self, attr: str, fn: Callable[[Any], Any] | None = None) -> Extractor:
        return self._extractor("physics", attr, fn)

    def g(self, attr: str, fn: Callable[[Any], Any] | None = None) -> Extractor:
        return self._extractor("graphics", attr, fn)

    def s(self, attr: str, fn: Callable[[Any], Any] | None = None) -> Extractor:
        return self._extractor("static", attr, fn)

    def _extractor(self, channel: str, attr: str, fn: Callable[[Any], Any] | None) -> Extractor:
        struct_type = self.structs[channel]

        def extract(payload: bytes, cache: Mapping[str, Any]) -> Any:
            val = getattr(_cached(channel, struct_type, payload, cache), attr)
            return fn(val) if fn is not None else val

        return extract

    def corner(self, attr: str, idx: int, fn: Callable[[float], Any] = float) -> Extractor:
        return self.p(attr, lambda arr: fn(arr[idx]))

    # ------------------------------------------------------------------ field map

    def build_field_map(self) -> dict[str, FieldSpec]:
        game_id = self.game_id
        session_types = self.session_types
        m: dict[str, FieldSpec] = {
            # session
            "session.game_id": FieldSpec("graphics", lambda _p, _c: game_id),
            "session.session_type": FieldSpec(
                "graphics", self.g("session", lambda v: session_types.get(int(v), SessionType.UNKNOWN))
            ),
            "session.track_name": FieldSpec("static", self.s("track", lambda v: wstr(v) or None)),
            "session.total_laps": FieldSpec(
                "graphics", self.g("numberOfLaps", lambda v: int(v) or None), min_val=1, max_val=500
            ),
            "session.session_time_left_s": FieldSpec(
                "graphics", self.g("sessionTimeLeft", lambda v: v / 1000.0 if v >= 0 else None), min_val=0.0
            ),
            "session.track_length_m": FieldSpec(
                "static", self.s("trackSPlineLength", lambda v: float(v) or None), min_val=100.0, max_val=30000.0
            ),
            # own car: timing
            "own_car.position": FieldSpec("graphics", self.g("position"), min_val=1, max_val=120),
            "own_car.current_lap": FieldSpec(
                "graphics", self.g("completedLaps", lambda v: int(v) + 1), min_val=1, max_val=1000
            ),
            "own_car.current_lap_time_ms": FieldSpec("graphics", self.g("iCurrentTime"), min_val=0),
            "own_car.last_lap_time_ms": FieldSpec("graphics", self.g("iLastTime", lap_ms)),
            "own_car.best_lap_time_ms": FieldSpec("graphics", self.g("iBestTime", lap_ms)),
            "own_car.sector": FieldSpec(
                "graphics", self.g("currentSectorIndex", lambda v: int(v) + 1), min_val=1, max_val=3
            ),
            "own_car.in_pits": FieldSpec(
                "graphics", lambda p, c: bool(self.g("isInPit")(p, c) or self.g("isInPitLane")(p, c))
            ),
            "own_car.mandatory_pit_done": FieldSpec("graphics", self.g("mandatoryPitDone", bool)),
            # own car: physics
            "own_car.speed_kph": FieldSpec("physics", self.p("speedKmh", float), min_val=0.0, max_val=500.0),
            "own_car.gear": FieldSpec("physics", self.p("gear", lambda v: int(v) - 1), min_val=-1, max_val=10),
            "own_car.rpm": FieldSpec("physics", self.p("rpms"), min_val=0, max_val=25000),
            "own_car.pit_limiter": FieldSpec("physics", self.p("pitLimiterOn", bool)),
            "own_car.brake_bias_pct": FieldSpec(
                "physics", self.p("brakeBias", lambda v: round(v * 100.0, 1)), min_val=1.0, max_val=99.0
            ),
            # fuel (litres -> kg)
            "fuel.fuel_in_tank_kg": FieldSpec(
                "physics", self.p("fuel", lambda v: round(v * FUEL_KG_PER_L, 3)), min_val=0.0, max_val=300.0
            ),
            "fuel.fuel_capacity_kg": FieldSpec(
                "static", self.s("maxFuel", lambda v: round(v * FUEL_KG_PER_L, 3) or None), min_val=1.0, max_val=300.0
            ),
            # tyres
            "tyres.compound": FieldSpec("graphics", self.g("tyreCompound", lambda v: wstr(v) or None)),
            # weather
            "weather.air_temp_c": FieldSpec("physics", self.p("airTemp", float), min_val=-40.0, max_val=80.0),
            "weather.track_temp_c": FieldSpec("physics", self.p("roadTemp", float), min_val=-40.0, max_val=90.0),
        }
        for i, c in enumerate(CORNERS):
            m[f"tyres.{c}.pressure_psi"] = FieldSpec(
                "physics", self.corner("wheelsPressure", i), min_val=5.0, max_val=60.0
            )
            m[f"tyres.{c}.inner_temp_c"] = FieldSpec(
                "physics", self.corner("tyreCoreTemperature", i), min_val=-20.0, max_val=250.0
            )
            m[f"tyres.{c}.brake_temp_c"] = FieldSpec(
                "physics", self.corner("brakeTemp", i), min_val=-20.0, max_val=1500.0
            )
            m[f"tyres.{c}.surface_temp_c"] = FieldSpec(
                "physics", self.corner("tyreTempM", i), min_val=-20.0, max_val=250.0
            )
            m[f"tyres.{c}.wear_pct"] = FieldSpec(
                "physics", self.corner("tyreWear", i, lambda v: round(100.0 - float(v), 3)),
                min_val=0.0, max_val=100.0,
            )
        return m

    # ------------------------------------------------------------------ overrides

    def session_key(self, graphics: Any, static: Any) -> tuple[Any, ...]:
        return (wstr(static.track), wstr(static.carModel), int(graphics.session))

    def native_override_fields(self) -> tuple[str, ...]:
        fields = (
            "session.session_uid",
            "own_car.sector1_time_ms",
            "own_car.sector2_time_ms",
            "own_car.lap_distance_m",
            "flags.flag",
        )
        return (*fields, *APP_NATIVE_FIELDS) if self.app else fields

    def override_channels(self) -> dict[str, tuple[str, ...]]:
        return {"session": ("graphics", "static"), "own_car": ("graphics",), "flags": ("graphics",)}

    def resolve_flag(self, graphics: Any) -> FlagType:
        return self.flags.get(int(graphics.flag), FlagType.NONE)

    def apply_flags(self, graphics: Any, flags: FlagsState) -> None:
        flags.flag = self.resolve_flag(graphics)

    def sector2_time(self, last_sector_ms: int | None, sector1_ms: int | None) -> int | None:
        """AC reports lastSectorTime per sector."""
        return last_sector_ms

    def lap_distance_m(self, graphics: Any, static: Any | None) -> float | None:
        if static is None or static.trackSPlineLength <= 0:
            return None
        return round(float(graphics.normalizedCarPosition) * float(static.trackSPlineLength), 1)

    def build_overrides(self, state: _DecoderState) -> list[Callable[[RawSnapshot, CanonicalFrame, set[str]], None]]:
        g_struct = self.structs["graphics"]
        s_struct = self.structs["static"]
        game_id = self.game_id

        def override(raw: RawSnapshot, frame: CanonicalFrame, changed: set[str]) -> None:
            if "graphics" not in raw.slots or not ({"graphics", "static"} & changed):
                return
            g = parse_block(g_struct, raw.slots["graphics"].data)
            st = parse_block(s_struct, raw.slots["static"].data) if "static" in raw.slots else None

            # session uid (needs static for track/car)
            if st is not None:
                uid = state.session.update(
                    self.session_key(g, st), int(g.completedLaps), float(g.distanceTraveled), raw.timestamp_s
                )
                if frame.session is None:
                    frame.session = SessionState(game_id=game_id, session_uid=uid)
                frame.session.session_uid = uid

            own = frame.own_car or OwnCarState()
            frame.own_car = own
            own.lap_distance_m = self.lap_distance_m(g, st)

            # sector times from lastSectorTime on sector transitions
            idx = int(g.currentSectorIndex)
            if idx != state.last_sector_index:
                last = lap_ms(g.lastSectorTime)
                if idx == 0:
                    state.sector1_ms = state.sector2_ms = None
                elif idx == 1 and state.last_sector_index == 0:
                    state.sector1_ms = last
                elif idx == 2 and state.last_sector_index == 1:
                    state.sector2_ms = self.sector2_time(last, state.sector1_ms)
                state.last_sector_index = idx
            own.sector1_time_ms = state.sector1_ms
            own.sector2_time_ms = state.sector2_ms

            flags = frame.flags or FlagsState()
            self.apply_flags(g, flags)
            frame.flags = flags

        overrides = [override]
        if self.app:
            overrides.append(
                build_app_override(
                    graphics_struct=g_struct,
                    physics_struct=self.structs["physics"],
                    session_types=self.session_types,
                )
            )
        return overrides

    # ------------------------------------------------------------------ factories

    def graphics_events(self, prev: Any, curr: Any, ts: float) -> list[NativeEvent]:
        """Native events derived from graphics changes (AC has none)."""
        return []

    def build_decoder(self) -> AcDecoder:
        state = _DecoderState(session=_SessionTracker(self.game_id))
        return AcDecoder(
            graphics_struct=self.structs["graphics"],
            physics_struct=self.structs["physics"],
            graphics_event_fn=self.graphics_events,
            game_id=self.game_id,
            field_map=self.build_field_map(),
            overrides=self.build_overrides(state),
            override_channels=self.override_channels(),
            native_override_fields=self.native_override_fields(),
        )

    def block_specs(self) -> dict[str, ShmBlockSpec]:
        return {
            "physics": ShmBlockSpec(SHM_BLOCK_NAMES["physics"], ctypes.sizeof(self.structs["physics"]), 0),
            "graphics": ShmBlockSpec(SHM_BLOCK_NAMES["graphics"], ctypes.sizeof(self.structs["graphics"]), 0),
            "static": ShmBlockSpec(SHM_BLOCK_NAMES["static"], ctypes.sizeof(self.structs["static"]), None),
            **({APP_CHANNEL: APP_BLOCK_SPEC} if self.app else {}),
        }


APP_BLOCK_SPEC = ShmBlockSpec(
    AC_APP_BLOCK_NAME,
    ctypes.sizeof(AcAppBlock),
    counter_offset=4,
    seqlock=True,
    missing_hint="AiRaceEngineer AC app not running: install it with "
    "'python -m racing.devtools.install_ac_app' and enable it in-game",
)

AC_SPEC = AcSpec()
