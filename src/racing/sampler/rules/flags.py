"""FlagRule: debounced detection of track flags, safety car states, and session finishes."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame, FlagType, SafetyCarStatus
from racing.common.event_types import EVENT_CATALOG
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule


def _ttl_for(event_type: str, created_at: float) -> float | None:
    spec = EVENT_CATALOG.get(event_type)
    if spec is None or spec.default_ttl_s is None:
        return None
    return created_at + spec.default_ttl_s


class FlagRule(EventRule):
    """Emits flag and safety-car transitions after consecutive sample debouncing."""

    def __init__(self, debounce_samples: int = 2) -> None:
        self.debounce_samples = max(1, int(debounce_samples))
        self._active_flag: FlagType = FlagType.NONE
        self._candidate_flag: FlagType | None = None
        self._flag_streak: int = 0

        self._active_sc: SafetyCarStatus = SafetyCarStatus.NONE
        self._candidate_sc: SafetyCarStatus | None = None
        self._sc_streak: int = 0

    def reset(self) -> None:
        self._active_flag = FlagType.NONE
        self._candidate_flag = None
        self._flag_streak = 0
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

        self._evaluate_flag(frame.flags.flag, frame.timestamp_s, lap, emitted)
        self._evaluate_safety_car(frame.flags.safety_car, frame.timestamp_s, lap, emitted)
        return emitted

    def _evaluate_flag(
        self,
        curr_flag: FlagType,
        ts: float,
        lap: int | None,
        out: list[EmittedEvent],
    ) -> None:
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
            out.append(
                EmittedEvent(
                    event_type="yellow_flag",
                    priority=EVENT_CATALOG["yellow_flag"].priority,
                    lap=lap,
                    created_at=ts,
                    valid_until=_ttl_for("yellow_flag", ts),
                    dedupe_key=f"flag:{curr_flag.value}:{lap}",
                    payload={"flag": curr_flag.value},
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
