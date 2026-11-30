"""FlagRule: debounced detection of track flags, safety car states, and session finishes."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import (
    CanonicalFrame,
    FlagsState,
    FlagType,
    NativeCode,
    SafetyCarStatus,
)
from racing.common.events.catalog import EventType
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.rules.debounce import Debouncer


def _yellow_location_details(flags: FlagsState) -> dict[str, Any]:
    yellow_types = (FlagType.YELLOW, FlagType.DOUBLE_YELLOW)
    yellow_sectors = [
        idx + 1 for idx, sf in enumerate(flags.sector_flags) if sf in yellow_types
    ]
    zones = flags.marshal_zones
    yellow_zones: list[dict[str, Any]] = []
    for idx, zone in enumerate(zones):
        if zone.flag not in yellow_types:
            continue
        start_frac = max(0.0, min(1.0, float(zone.start_frac)))
        end_frac = (
            max(start_frac, min(1.0, float(zones[idx + 1].start_frac)))
            if idx + 1 < len(zones)
            else 1.0
        )
        yellow_zones.append(
            {
                "zone_index": idx + 1,
                "start_pct": round(start_frac * 100.0, 1),
                "end_pct": round(end_frac * 100.0, 1),
                "sector": min(3, max(1, int(start_frac * 3.0) + 1)),
                "flag": zone.flag.value,
            }
        )
    details: dict[str, Any] = {}
    if yellow_sectors:
        details["sector"] = yellow_sectors[0]
        details["sectors"] = yellow_sectors
    elif yellow_zones:
        zone_sectors = sorted({int(z["sector"]) for z in yellow_zones})
        details["sector"] = zone_sectors[0]
        details["sectors"] = zone_sectors
    if yellow_zones:
        details["zones"] = yellow_zones
    return details


_ONCE_PER_LAP: dict[FlagType, EventType] = {
    FlagType.BLUE: EventType.BLUE_FLAG,
    FlagType.WHITE: EventType.LAST_LAP,
    FlagType.BLACK: EventType.BLACK_FLAG,
    FlagType.ORANGE: EventType.ORANGE_FLAG,
}


_YELLOWS = (FlagType.YELLOW, FlagType.DOUBLE_YELLOW)
# States that end a yellow only after the clear hold; red, black, orange, chequered and penalty
# flags are never held back behind a yellow.
_CLEARING = (FlagType.GREEN, FlagType.NONE, FlagType.BLUE, FlagType.WHITE)
_SC_ACTIVE = (SafetyCarStatus.VIRTUAL, SafetyCarStatus.FULL)


def _event(
    event_type: EventType,
    ts: float,
    lap: int | None,
    dedupe_key: str,
    payload: dict[str, Any],
    expire_types: tuple[EventType, ...] = (),
) -> EmittedEvent:
    return EmittedEvent.from_catalog(
        event_type, lap=lap, created_at=ts, dedupe_key=dedupe_key, payload=payload, expire_types=expire_types
    )


def _green(ts: float, lap: int | None, payload: dict[str, Any], expire: tuple[EventType, ...]) -> EmittedEvent:
    return _event(EventType.GREEN_FLAG, ts, lap, f"flag:green:{lap}", payload, expire)


class RaceStart:
    """Whether the race has started, and the green that starts it.

    The start is F1's lights out after start lights (F1 also sends a lights out before the
    formation lap, which does not count), or the first green after a formation lap or grid.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.formation_seen = False
        self.start_lights_seen = False
        self.started = False

    def observe(self, frame: CanonicalFrame, lap: int | None) -> EmittedEvent | None:
        """Track formation and start lights; returns the lights-out green."""
        if frame.flags is not None and frame.flags.safety_car == SafetyCarStatus.FORMATION:
            self.formation_seen = True
        if lap is not None and lap >= 2:
            self.formation_seen = False  # the race is clearly running; no late "race start"
        start: EmittedEvent | None = None
        for native in frame.native_events:
            if native.code == NativeCode.START_LIGHTS:
                self.start_lights_seen = True
            elif native.code == NativeCode.LIGHTS_OUT and self.start_lights_seen and not self.started:
                self.start_lights_seen = False
                self.formation_seen = False
                self.started = True
                start = _green(frame.timestamp_s, lap, {"cleared": "start_lights", "race_start": True},
                               (EventType.YELLOW_FLAG,))
        return start

    def awaiting_green(self, flags: FlagsState) -> bool:
        """A green now would be the start: after a formation lap, once it has ended."""
        return self.formation_seen and not self.started and flags.safety_car != SafetyCarStatus.FORMATION

    def start_by_green(self) -> None:
        self.started = True
        self.formation_seen = False


class SafetyCarTracker:
    """Debounced safety car phases: deployed (full or virtual), in this lap, and back to racing.

    Back to racing is a green flag marked as a restart (it plays the race-start callout). Each
    deployment gets one "in this lap" warning.
    """

    def __init__(self, samples: int) -> None:
        self.state = Debouncer(SafetyCarStatus.NONE, samples)
        self.ending = Debouncer(False, samples)
        self.deployments = 0
        self.warned = False

    def reset(self) -> None:
        self.state.reset()
        self.ending.reset()
        self.deployments = 0
        self.warned = False

    def observe(self, flags: FlagsState, ts: float, lap: int | None) -> list[EmittedEvent]:
        change = self.state.observe(flags.safety_car)
        self.ending.observe(bool(flags.safety_car_ending))
        events: list[EmittedEvent] = []
        if change is not None:
            if change.current in _SC_ACTIVE:
                if change.previous not in _SC_ACTIVE:
                    self.deployments += 1
                    self.warned = False
                events.append(_event(EventType.SAFETY_CAR, ts, lap, f"sc:{change.current.value}:{lap}",
                                     {"status": change.current.value, "active": True}))
            elif change.current == SafetyCarStatus.NONE and change.previous in _SC_ACTIVE:
                cleared = "vsc" if change.previous == SafetyCarStatus.VIRTUAL else "safety_car"
                events.append(_green(ts, lap, {"cleared": cleared, "restart": True},
                                     (EventType.SAFETY_CAR, EventType.YELLOW_FLAG)))
        if self.ending.active and self.state.active in _SC_ACTIVE and not self.warned:
            self.warned = True
            events.append(_event(EventType.SAFETY_CAR, ts, lap, f"sc:ending:{self.deployments}",
                                 {"status": "ending", "previous": self.state.active.value, "active": True}))
        return events


class FlagRule(EventRule):
    """Emits flag and safety-car transitions after consecutive sample debouncing.

    A yellow only clears (to green or none) after it has stayed clear for ``clear_hold_s``.
    Local yellows flicker as cars pass a stopped car (seen in ACC), and an engineer would not
    call "green" and "yellow" again every second either. Blue, white (last lap), black and
    orange are announced once per lap.
    """

    def __init__(self, debounce_samples: int = 2, clear_hold_s: float = 3.0) -> None:
        self.clear_hold_s = max(0.0, float(clear_hold_s))
        self.flag = Debouncer(FlagType.NONE, debounce_samples)
        self.safety_car = SafetyCarTracker(debounce_samples)
        self.race_start = RaceStart()
        self._clear_since: float | None = None
        self._restart_cleared_yellow = False
        # event_type -> lap it was last announced on (once-per-lap flags)
        self._announced_lap: dict[str, int | None] = {}

    def reset(self) -> None:
        self.flag.reset()
        self.safety_car.reset()
        self.race_start.reset()
        self._clear_since = None
        self._restart_cleared_yellow = False
        self._announced_lap = {}

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if frame.flags is None:
            return []
        lap = frame.own_car.current_lap if frame.own_car is not None else None
        ts = frame.timestamp_s
        safety_car = self.safety_car.observe(frame.flags, ts, lap)
        if any(ev.event_type == EventType.GREEN_FLAG for ev in safety_car):
            self._restart_cleared_yellow = True  # the restart already said "green"
        events = [self.race_start.observe(frame, lap), self._evaluate_flag(frame.flags, ts, lap), *safety_car]
        return [ev for ev in events if ev is not None]

    def _held_yellow(self, flag: FlagType, ts: float) -> bool:
        """True while a clearing flag must wait for the yellow's clear hold."""
        if not (self.flag.active in _YELLOWS and flag in _CLEARING):
            self._clear_since = None
            return False
        if self._clear_since is None:
            self._clear_since = ts
        return ts - self._clear_since < self.clear_hold_s

    def _evaluate_flag(self, flags: FlagsState, ts: float, lap: int | None) -> EmittedEvent | None:
        curr = flags.flag
        if self._held_yellow(curr, ts):
            # The yellow stays open, but a blue/white shown meanwhile is still announced
            # (debounced, once per lap) without ending the yellow.
            if curr in _ONCE_PER_LAP:
                return self._announce_once(curr, ts, lap) if self.flag.confirmed(curr) else None
            self.flag.drop_candidate()
            return None

        change = self.flag.observe(curr)
        if change is None:
            return None
        prev = change.previous
        if curr in _YELLOWS:
            self._restart_cleared_yellow = False
            payload = {"flag": curr.value, **_yellow_location_details(flags)}
            return _event(EventType.YELLOW_FLAG, ts, lap, f"flag:{curr.value}:{lap}", payload)
        if curr == FlagType.GREEN:
            return self._green_after(prev, flags, ts, lap)
        if curr == FlagType.RED:
            return _event(EventType.RED_FLAG, ts, lap, f"flag:red:{lap}", {"flag": "red"}, (EventType.YELLOW_FLAG,))
        if curr in _ONCE_PER_LAP:
            return self._announce_once(curr, ts, lap)
        if curr == FlagType.CHEQUERED:
            return _event(EventType.RACE_FINISHED, ts, lap, "flag:chequered", {"flag": "chequered"})
        return None

    def _green_after(self, prev: FlagType, flags: FlagsState, ts: float, lap: int | None) -> EmittedEvent | None:
        """Green ends a yellow, restarts after a red, or starts the race after the formation."""
        if prev in _YELLOWS and self._restart_cleared_yellow:
            self._restart_cleared_yellow = False
            return None
        if prev in _YELLOWS or prev == FlagType.RED:
            payload: dict[str, Any] = {"cleared": prev.value}
            if prev == FlagType.RED:
                payload["restart"] = True
            expire = (EventType.YELLOW_FLAG, EventType.RED_FLAG) if prev == FlagType.RED else (EventType.YELLOW_FLAG,)
            self.race_start.formation_seen = False
            return _green(ts, lap, payload, expire)
        if self.race_start.awaiting_green(flags):
            self.race_start.start_by_green()
            return _green(ts, lap, {"cleared": "formation", "race_start": True}, (EventType.YELLOW_FLAG,))
        return None

    def _announce_once(self, flag: FlagType, ts: float, lap: int | None) -> EmittedEvent | None:
        """A once-per-lap flag event (blue flickers while being lapped and white stays up for the
        whole final lap, so interruptions must not re-announce them within a lap)."""
        event_type = _ONCE_PER_LAP[flag]
        if event_type in self._announced_lap and self._announced_lap[event_type] == lap:
            return None
        self._announced_lap[event_type] = lap
        return _event(event_type, ts, lap, f"flag:{flag.value}:{lap}", {"flag": flag.value})
