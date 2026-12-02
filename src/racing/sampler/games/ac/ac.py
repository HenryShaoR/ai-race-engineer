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
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, ClassVar

from racing.common.canonical import (
    CanonicalFrame,
    FlagsState,
    FlagType,
    NativeEvent,
    OwnCarState,
    SessionState,
    SessionType,
)
from racing.common.config import SamplerConfig
from racing.common.units import CORNERS, lap_ms, litres_to_kg, ms_to_s
from racing.sampler.buffers.base import RawSlot, RawSnapshot, TelemetryBuffer
from racing.sampler.buffers.shm import ShmBlockSpec
from racing.sampler.buffers.shm_consistency import Counter, Seqlock
from racing.sampler.decoders.base import GameDecoder
from racing.sampler.decoders.components.session_uid import SessionUidTracker
from racing.sampler.decoders.field_map import ExtractorFn, FieldMapDecoder, FieldSpec, view_field
from racing.sampler.decoders.overrides import FrameOverride
from racing.sampler.game_spec import ShmGameSpec, TransportExtension
from racing.sampler.games.ac.app import APP_CHANNEL, AppOverride
from racing.sampler.games.ac.structs import (
    AC_APP_BLOCK_NAME,
    AC_STRUCTS,
    AcAppBlock,
    parse_block,
    wstr,
)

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

@dataclass(frozen=True)
class CarDamageScale:
    """How a game's physics.carDamage (front, rear, left, right, centre) reads as percent.

    The values have no documented unit or upper bound, so 100 % is the level of a wrecked car
    seen in a crash recording, and only the first ``zones`` values are compared.
    """

    destroyed: float  # carDamage of a car wrecked beyond driving
    zones: int = 5

    def pct(self, car_damage: Any) -> float:
        return damage_pct(list(car_damage)[: self.zones], 100.0 / self.destroyed)


def damage_pct(values: Any, pct_per_unit: float) -> float:
    """The worst of a damage array as percent, capped at 100."""
    return round(min(100.0, max(float(v) for v in values) * pct_per_unit), 1)


# AC, from a crash recording (2026-11-29) that broke the front-left suspension and the engine
# and damaged the front and right body: front 175, right 187. The centre value is the worst
# zone, so all five are compared. AC only reports damage when the server's damage setting is
# on; it never reported suspension damage, and it has no engine state.
AC_CAR_DAMAGE = CarDamageScale(destroyed=180.0)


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

class _SessionTracker(SessionUidTracker[tuple[int, float]]):
    """Restart: completedLaps decreasing or distanceTraveled dropping by more than 100 m.

    Progress is ``(completed_laps, distance_m)``.
    """

    _last: tuple[int, float] | None = None

    def is_restart(self, progress: tuple[int, float]) -> bool:
        if self._last is None:
            return False
        (laps, distance), (last_laps, last_distance) = progress, self._last
        return laps < last_laps or distance < last_distance - 100.0

    def observe(self, progress: tuple[int, float]) -> None:
        self._last = progress


@dataclass
class AcView:
    """One tick's blocks, each parsed once (None when the block is missing or not live)."""

    physics: Any | None
    graphics: Any | None
    static: Any | None
    # The snapshot's slots, for overrides fed by a second source (AC app, ACC broadcast).
    slots: Mapping[str, RawSlot]


# (previous accepted graphics or None, current graphics, timestamp) -> native events
GraphicsEventFn = Callable[[Any, Any, float], list[NativeEvent]]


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
        structs: Mapping[str, type[ctypes.Structure]],
        graphics_event_fn: GraphicsEventFn | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._structs = structs
        self._graphics_event_fn = graphics_event_fn
        self._event_graphics: RawSlot | None = None
        self._accepted_graphics: RawSlot | None = None
        self._hold_since: float | None = None

    def _parse(self, channel: str, slot: RawSlot | None) -> Any | None:
        return parse_block(self._structs[channel], slot.data) if slot is not None else None

    def prepare(self, raw: RawSnapshot) -> tuple[RawSnapshot, AcView]:
        graphics = self._parse("graphics", raw.slots.get("graphics"))
        physics = self._parse("physics", raw.slots.get("physics"))
        live = graphics is not None and int(graphics.status) in _LIVE_STATUSES
        physics_ready = physics is not None and any(p > 0.0 for p in physics.wheelsPressure)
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
        view = AcView(
            physics=physics if "physics" in slots else None,
            graphics=self._parse("graphics", slots.get("graphics")),
            static=self._parse("static", slots.get("static")),
            slots=slots,
        )
        return raw, view

    def derive_events(self, view: AcView, frame: CanonicalFrame) -> list[NativeEvent]:
        current = view.slots.get("graphics")
        if self._graphics_event_fn is None or current is None:
            return []
        prev = self._event_graphics
        if prev is not None and prev.seq == current.seq:
            return []
        self._event_graphics = current
        return self._graphics_event_fn(self._parse("graphics", prev), view.graphics, frame.timestamp_s)

    def _consistent_graphics(self, slot: RawSlot, ts: float) -> RawSlot:
        accepted = self._accepted_graphics
        if accepted is not None and accepted.seq != slot.seq:
            prev = self._parse("graphics", accepted)
            curr = self._parse("graphics", slot)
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


# ---------------------------------------------------------------------- overrides


class _AcOverride(FrameOverride[AcView]):
    channels = frozenset({"graphics"})

    def __init__(self, spec: AcSpec) -> None:
        self.spec = spec

    def applies(self, view: AcView) -> bool:
        return view.graphics is not None


class SessionOverride(_AcOverride):
    """Synthesised session uid: needs static for the track and car."""

    channels = frozenset({"graphics", "static"})
    provides = ("session.session_uid",)

    def __init__(self, spec: AcSpec) -> None:
        super().__init__(spec)
        self.tracker = _SessionTracker(spec.game_id)

    def applies(self, view: AcView) -> bool:
        return view.graphics is not None and view.static is not None

    def apply(self, view: AcView, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        g = view.graphics
        key = self.spec.session_key(g, view.static)
        uid = self.tracker.update(key, (int(g.completedLaps), float(g.distanceTraveled)), raw.timestamp_s)
        if frame.session is None:
            frame.session = SessionState(game_id=self.spec.game_id, session_uid=uid)
        frame.session.session_uid = uid


class LapDistanceOverride(_AcOverride):
    """Lap distance from the normalised spline position and the static spline length."""

    channels = frozenset({"graphics", "static"})
    provides = ("own_car.lap_distance_m",)

    def apply(self, view: AcView, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        st = view.static
        own = frame.own_car = frame.own_car or OwnCarState()
        if st is None or st.trackSPlineLength <= 0:
            own.lap_distance_m = None
            return
        own.lap_distance_m = round(float(view.graphics.normalizedCarPosition) * float(st.trackSPlineLength), 1)


def sector_group(index: int, count: int) -> int:
    """The canonical sector (0-2) of the game's sector ``index`` on a track with ``count`` sectors.

    The canonical model has three sectors. An AC track can define more (the Nordschleife has
    many): they are grouped into thirds, so S1-S3 do not match AC's own in-game splits there.
    """
    return min(2, index * 3 // max(3, count))


class SectorOverride(_AcOverride):
    """Current sector and sector 1/2 times, with a track's sectors grouped into three.

    The cumulative split (lap start to the end of each game sector) is tracked as the sector
    index moves on; S1 and S2 are read where the grouped sector changes.
    """

    channels = frozenset({"graphics", "static"})
    provides = ("own_car.sector", "own_car.sector1_time_ms", "own_car.sector2_time_ms")

    def __init__(self, spec: AcSpec) -> None:
        super().__init__(spec)
        self.last_index: int | None = None
        self.split_ms: int | None = None  # lap start to the end of the last completed game sector
        self.sector1_ms: int | None = None
        self.sector2_ms: int | None = None

    def _sector_count(self, view: AcView) -> int:
        count = int(getattr(view.static, "sectorCount", 0) or 0) if view.static is not None else 0
        return count if count > 0 else 3

    def _on_index_change(self, idx: int, last_sector_ms: int | None, count: int) -> None:
        if idx == 0:
            self.split_ms, self.sector1_ms, self.sector2_ms = 0, None, None
            return
        if self.last_index is None or idx != self.last_index + 1:
            self.split_ms = None  # joined mid-lap or skipped a sector: splits unknown until the line
            return
        self.split_ms = self.spec.cumulative_split(last_sector_ms, self.split_ms)
        group, previous = sector_group(idx, count), sector_group(self.last_index, count)
        if group == previous or self.split_ms is None:
            return
        if group == 1:
            self.sector1_ms = self.split_ms
        elif group == 2 and self.sector1_ms is not None and self.split_ms > self.sector1_ms:
            self.sector2_ms = self.split_ms - self.sector1_ms

    def apply(self, view: AcView, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        g = view.graphics
        idx = int(g.currentSectorIndex)
        count = self._sector_count(view)
        if idx != self.last_index:
            self._on_index_change(idx, lap_ms(g.lastSectorTime), count)
            self.last_index = idx
        own = frame.own_car = frame.own_car or OwnCarState()
        own.sector = sector_group(idx, count) + 1 if idx >= 0 else None
        own.sector1_time_ms = self.sector1_ms
        own.sector2_time_ms = self.sector2_ms


class FlagsOverride(_AcOverride):
    provides = ("flags.flag",)

    def apply(self, view: AcView, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        flags = frame.flags or FlagsState()
        self.spec.apply_flags(view.graphics, flags)
        frame.flags = flags


@dataclass(frozen=True)
class AcSpec(ShmGameSpec):
    """Field map and decoder factory for Assetto Corsa; subclassed by AccSpec."""

    game_id: str = "ac"
    process_names: ClassVar[tuple[str, ...]] = ("acs.exe", "acs_x86.exe")
    structs: Mapping[str, type[ctypes.Structure]] = field(default_factory=lambda: dict(AC_STRUCTS))
    session_types: Mapping[int, SessionType] = field(default_factory=lambda: dict(AC_SESSION_TYPES))
    flags: Mapping[int, FlagType] = field(default_factory=lambda: dict(AC_FLAGS))
    car_damage: CarDamageScale = AC_CAR_DAMAGE
    # AC only: also read the AiRaceEngineer in-game app's block (channel "cars": other cars).
    app: bool = False

    def with_app(self, enabled: bool = True) -> AcSpec:
        return replace(self, app=enabled)

    def extension(self) -> TransportExtension | None:
        return None if self.app else AcAppExtension(self)

    # ------------------------------------------------------------------ extractors

    def player_coordinates(self, view: AcView, axis: int) -> float | None:
        """The player's world position on ``axis`` (AC: carCoordinates is the player's own)."""
        return round(float(view.graphics.carCoordinates[axis]), 1) if view.graphics is not None else None

    def p(self, attr: str, fn: Callable[[Any], Any] | None = None) -> ExtractorFn:
        return self._extractor("physics", attr, fn)

    def g(self, attr: str, fn: Callable[[Any], Any] | None = None) -> ExtractorFn:
        return self._extractor("graphics", attr, fn)

    def s(self, attr: str, fn: Callable[[Any], Any] | None = None) -> ExtractorFn:
        return self._extractor("static", attr, fn)

    def _extractor(self, channel: str, attr: str, fn: Callable[[Any], Any] | None) -> ExtractorFn:
        def read(view: AcView) -> Any:
            block = getattr(view, channel)
            if block is None:
                return None
            val = getattr(block, attr)
            return fn(val) if fn is not None else val

        return view_field(read)

    def corner(self, attr: str, idx: int, fn: Callable[[float], Any] = float) -> ExtractorFn:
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
                "graphics", self.g("sessionTimeLeft", lambda v: ms_to_s(v) if v >= 0 else None), min_val=0.0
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
            "own_car.in_pits": FieldSpec(
                "graphics", view_field(lambda v: bool(v.graphics.isInPit or v.graphics.isInPitLane) if v.graphics else None)
            ),
            "own_car.mandatory_pit_done": FieldSpec("graphics", self.g("mandatoryPitDone", bool)),
            "own_car.world_x": FieldSpec("graphics", view_field(lambda v: self.player_coordinates(v, 0))),
            "own_car.world_z": FieldSpec("graphics", view_field(lambda v: self.player_coordinates(v, 2))),
            # own car: physics
            "own_car.speed_kph": FieldSpec("physics", self.p("speedKmh", float), min_val=0.0, max_val=500.0),
            "own_car.gear": FieldSpec("physics", self.p("gear", lambda v: int(v) - 1), min_val=-1, max_val=10),
            "own_car.rpm": FieldSpec("physics", self.p("rpms"), min_val=0, max_val=25000),
            "own_car.throttle_pct": FieldSpec("physics", self.p("gas"), transform=lambda v: round(float(v) * 100.0, 1), min_val=0.0, max_val=100.0),
            "own_car.brake_pct": FieldSpec("physics", self.p("brake"), transform=lambda v: round(float(v) * 100.0, 1), min_val=0.0, max_val=100.0),
            "own_car.steer_pct": FieldSpec("physics", self.p("steerAngle"), transform=lambda v: round(float(v) * 100.0, 1), min_val=-100.0, max_val=100.0),
            "own_car.pit_limiter": FieldSpec("physics", self.p("pitLimiterOn", bool)),
            "own_car.brake_bias_pct": FieldSpec(
                "physics", self.p("brakeBias", lambda v: round(v * 100.0, 1)), min_val=1.0, max_val=99.0
            ),
            # damage: carDamage is front, rear, left, right, centre
            "own_car.aero_damage_pct": FieldSpec(
                "physics", self.p("carDamage", self.car_damage.pct)
            ),
            # fuel (litres -> kg)
            "fuel.fuel_in_tank_kg": FieldSpec(
                "physics", self.p("fuel", litres_to_kg), min_val=0.0, max_val=300.0
            ),
            "fuel.fuel_capacity_kg": FieldSpec(
                "static", self.s("maxFuel", lambda v: litres_to_kg(v) or None), min_val=1.0, max_val=300.0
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

    def resolve_flag(self, graphics: Any) -> FlagType:
        return self.flags.get(int(graphics.flag), FlagType.NONE)

    def apply_flags(self, graphics: Any, flags: FlagsState) -> None:
        flags.flag = self.resolve_flag(graphics)

    def cumulative_split(self, last_sector_ms: int | None, split_ms: int | None) -> int | None:
        """The split at the end of the sector just completed. AC reports each sector's own time."""
        return None if last_sector_ms is None or split_ms is None else split_ms + last_sector_ms

    def overrides(self) -> list[FrameOverride[AcView]]:
        out: list[FrameOverride[AcView]] = [
            SessionOverride(self), LapDistanceOverride(self), SectorOverride(self), FlagsOverride(self)
        ]
        if self.app:
            out.append(AppOverride(self.session_types))
        return out

    # ------------------------------------------------------------------ factories

    def graphics_events(self, prev: Any, curr: Any, ts: float) -> list[NativeEvent]:
        """Native events derived from graphics changes (AC has none)."""
        return []

    def build_decoder(self) -> AcDecoder:
        return AcDecoder(
            structs=self.structs,
            graphics_event_fn=self.graphics_events,
            game_id=self.game_id,
            field_map=self.build_field_map(),
            overrides=self.overrides(),
        )

    def block_specs(self) -> dict[str, ShmBlockSpec]:
        return {
            "physics": ShmBlockSpec(SHM_BLOCK_NAMES["physics"], ctypes.sizeof(self.structs["physics"]), Counter()),
            "graphics": ShmBlockSpec(SHM_BLOCK_NAMES["graphics"], ctypes.sizeof(self.structs["graphics"]), Counter()),
            "static": ShmBlockSpec(SHM_BLOCK_NAMES["static"], ctypes.sizeof(self.structs["static"])),
            **({APP_CHANNEL: APP_BLOCK_SPEC} if self.app else {}),
        }


APP_BLOCK_SPEC = ShmBlockSpec(
    AC_APP_BLOCK_NAME,
    ctypes.sizeof(AcAppBlock),
    Seqlock(offset=4),
    missing_hint="AiRaceEngineer AC app not running: install it with "
    "'python -m racing.devtools.install_ac_app' and enable it in-game",
)

class AcAppExtension(TransportExtension):
    """Our in-game app's block (other cars, lap validity) next to AC's own blocks."""

    description = "AiRaceEngineer app"

    def __init__(self, spec: AcSpec) -> None:
        self.spec = spec.with_app()

    def enabled(self, cfg: SamplerConfig) -> bool:
        return cfg.games.ac.app.enabled

    def build_decoder(self) -> GameDecoder:
        return self.spec.build_decoder()

    def build_live_buffer(self, cfg: SamplerConfig) -> TelemetryBuffer:
        return self.spec.build_base_live_buffer(cfg)


AC_SPEC = AcSpec()
