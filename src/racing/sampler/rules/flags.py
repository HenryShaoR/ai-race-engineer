"""FlagRule: debounced detection of track flags, safety car states, and session finishes."""

from __future__ import annotations

from typing import Any

from racing.common.canonical import CanonicalFrame, FlagType, FlagsState, SafetyCarStatus
from racing.common.event_types import EVENT_CATALOG
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule


def _ttl_for(event_type: str, created_at: float) -> float | None:
    spec = EVENT_CATALOG.get(event_type)
    if spec is None or spec.default_ttl_s is None:
        return None
    return created_at + spec.default_ttl_s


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


class FlagRule(EventRule):
    """Emits flag and safety-car transitions after consecutive sample debouncing."""

    def __init__(self, debounce_samples: int = 2) -> None:
        self.debounce_samples = max(1, int(debounce_samples))
        self._active_flag: FlagType = FlagType.NONE
        self._candidate_flag: FlagType | None = None
        self._flag_streak: int = 0
        self._blue_announced_lap: int | None = None
        self._blue_announced: bool = False

        self._active_sc: SafetyCarStatus = SafetyCarStatus.NONE
        self._candidate_sc: SafetyCarStatus | None = None
        self._sc_streak: int = 0

    def reset(self) -> None:
        self._active_flag = FlagType.NONE
        self._candidate_flag = None
        self._flag_streak = 0
        self._blue_announced_lap = None
        self._blue_announced = False
        self._active_sc = SafetyCarStatus.NONE
        self._candidate_sc = None
        self._sc_streak = 0

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        if ctx.session_changed or ctx.rewound:
            self.reset()
        if frame.flags is None:
            return []

        lap = frame.own_car.current_lap if frame.own_car is not None else None
        emitted: list[EmittedEvent] = []

        self._evaluate_flag(frame.flags, frame.timestamp_s, lap, emitted)
        self._evaluate_safety_car(frame.flags.safety_car, frame.timestamp_s, lap, emitted)
        return emitted

    def _evaluate_flag(
        self,
        flags: FlagsState,
        ts: float,
        lap: int | None,
        out: list[EmittedEvent],
    ) -> None:
        curr_flag = flags.flag
        if curr_flag == self._active_flag:
            self._candidate_flag = None
            self._flag_streak = 0
            return

        if curr_flag == self._candidate_flag:
            self._flag_streak += 1
        else:
            self._candidate_flag = curr_flag
            self._flag_streak = 1

        if self._flag_streak < self.debounce_samples:
            return

        prev_flag = self._active_flag
        self._active_flag = curr_flag
        self._candidate_flag = None
        self._flag_streak = 0

        if curr_flag in (FlagType.YELLOW, FlagType.DOUBLE_YELLOW):
            payload = {"flag": curr_flag.value, **_yellow_location_details(flags)}
            out.append(
                EmittedEvent(
                    event_type="yellow_flag",
                    priority=EVENT_CATALOG["yellow_flag"].priority,
                    lap=lap,
                    created_at=ts,
                    valid_until=_ttl_for("yellow_flag", ts),
                    dedupe_key=f"flag:{curr_flag.value}:{lap}",
                    payload=payload,
                )
            )
        elif curr_flag == FlagType.GREEN and prev_flag in (
            FlagType.YELLOW,
            FlagType.DOUBLE_YELLOW,
        ):
            out.append(
                EmittedEvent(
                    event_type="green_flag",
                    priority=EVENT_CATALOG["green_flag"].priority,
                    lap=lap,
                    created_at=ts,
                    valid_until=_ttl_for("green_flag", ts),
                    dedupe_key=f"flag:green:{lap}",
                    payload={"cleared": prev_flag.value},
                    expire_types=("yellow_flag",),
                )
            )
        elif curr_flag == FlagType.RED:
            out.append(
                EmittedEvent(
                    event_type="red_flag",
                    priority=EVENT_CATALOG["red_flag"].priority,
                    lap=lap,
                    created_at=ts,
                    valid_until=_ttl_for("red_flag", ts),
                    dedupe_key=f"flag:red:{lap}",
                    payload={"flag": "red"},
                    expire_types=("yellow_flag",),
                )
            )
        elif curr_flag == FlagType.BLUE:
            # Blue flags flicker on/off while being lapped; announce at most once per lap.
            if self._blue_announced and self._blue_announced_lap == lap:
                return
            self._blue_announced = True
            self._blue_announced_lap = lap
            out.append(
                self._simple_flag_event("blue_flag", ts, lap, f"flag:blue:{lap}", {"flag": "blue"})
            )
        elif curr_flag == FlagType.WHITE:
            out.append(
                self._simple_flag_event("last_lap", ts, lap, f"flag:white:{lap}", {"flag": "white"})
            )
        elif curr_flag == FlagType.BLACK:
            out.append(
                self._simple_flag_event("black_flag", ts, lap, f"flag:black:{lap}", {"flag": "black"})
            )
        elif curr_flag == FlagType.ORANGE:
            out.append(
                self._simple_flag_event(
                    "orange_flag", ts, lap, f"flag:orange:{lap}", {"flag": "orange"}
                )
            )
        elif curr_flag == FlagType.CHEQUERED:
            out.append(
                EmittedEvent(
                    event_type="race_finished",
                    priority=EVENT_CATALOG["race_finished"].priority,
                    lap=lap,
                    created_at=ts,
                    valid_until=_ttl_for("race_finished", ts),
                    dedupe_key="flag:chequered",
                    payload={"flag": "chequered"},
                )
            )

    @staticmethod
    def _simple_flag_event(
        event_type: str,
        ts: float,
        lap: int | None,
        dedupe_key: str,
        payload: dict[str, Any],
    ) -> EmittedEvent:
        return EmittedEvent(
            event_type=event_type,
            priority=EVENT_CATALOG[event_type].priority,
            lap=lap,
            created_at=ts,
            valid_until=_ttl_for(event_type, ts),
            dedupe_key=dedupe_key,
            payload=payload,
        )

    def _evaluate_safety_car(
        self,
        curr_sc: SafetyCarStatus,
        ts: float,
        lap: int | None,
        out: list[EmittedEvent],
    ) -> None:
        if curr_sc == self._active_sc:
            self._candidate_sc = None
            self._sc_streak = 0
            return

        if curr_sc == self._candidate_sc:
            self._sc_streak += 1
        else:
            self._candidate_sc = curr_sc
            self._sc_streak = 1

        if self._sc_streak < self.debounce_samples:
            return

        prev_sc = self._active_sc
        self._active_sc = curr_sc
        self._candidate_sc = None
        self._sc_streak = 0

        if curr_sc in (SafetyCarStatus.VIRTUAL, SafetyCarStatus.FULL):
            out.append(
                EmittedEvent(
                    event_type="safety_car",
                    priority=EVENT_CATALOG["safety_car"].priority,
                    lap=lap,
                    created_at=ts,
                    valid_until=_ttl_for("safety_car", ts),
                    dedupe_key=f"sc:{curr_sc.value}:{lap}",
                    payload={"status": curr_sc.value, "active": True},
                )
            )
        elif curr_sc == SafetyCarStatus.NONE and prev_sc in (
            SafetyCarStatus.VIRTUAL,
            SafetyCarStatus.FULL,
        ):
            out.append(
                EmittedEvent(
                    event_type="safety_car",
                    priority=EVENT_CATALOG["safety_car"].priority,
                    lap=lap,
                    created_at=ts,
                    valid_until=_ttl_for("safety_car", ts),
                    dedupe_key=f"sc:ending:{lap}",
                    payload={"status": "ending", "previous": prev_sc.value, "active": False},
                    expire_types=("safety_car",),
                )
            )
