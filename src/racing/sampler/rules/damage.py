"""DamageRule: announces new damage to the player's car, once per hit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from racing.common.canonical import CanonicalFrame, OwnCarState
from racing.common.events.catalog import EventType
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule

# A damage percentage must rise this much above the last announced level to be new damage.
MIN_DAMAGE_INCREASE_PCT = 5.0

# OwnCarState fields the payload reports, whatever the area.
DAMAGE_FIELDS = (
    "aero_damage_pct", "engine_damage_pct", "suspension_damage_pct", "part_detached", "engine_overheating",
    "engine_failed",
)


@dataclass(eq=False)  # each area is one stateful object, keyed by identity
class DamageArea:
    """One kind of damage, followed as a level: a percentage, or 0/1 for a yes/no flag.

    ``baseline`` is the level last announced. It follows the level down (a repair, or a rewind
    to before a hit), so damage after that is announced again.
    """

    name: str
    field: str
    min_increase: float
    is_flag: bool = False
    baseline: float | None = None

    def level(self, own: OwnCarState) -> float | None:
        value = getattr(own, self.field)
        return float(value) if value is not None else None

    def follow(self, level: float) -> None:
        """The first level is the baseline (damage from before is not new); a fall lowers it."""
        if self.baseline is None or level < self.baseline:
            self.baseline = level

    def increase(self, level: float) -> float | None:
        """How far ``level`` is above the baseline, when that is new damage."""
        if self.baseline is None or level - self.baseline < self.min_increase:
            return None
        return level - self.baseline


def _areas() -> tuple[DamageArea, ...]:
    """Every area, the yes/no ones most severe first."""
    pct = MIN_DAMAGE_INCREASE_PCT
    return (
        DamageArea("engine_failed", "engine_failed", 1.0, is_flag=True),
        DamageArea("detached", "part_detached", 1.0, is_flag=True),
        DamageArea("overheating", "engine_overheating", 1.0, is_flag=True),
        DamageArea("aero", "aero_damage_pct", pct),
        DamageArea("engine", "engine_damage_pct", pct),
        DamageArea("suspension", "suspension_damage_pct", pct),
    )


class HitTimer:
    """Waits for a hit to finish: damage climbs in steps over a fraction of a second, so it is
    announced once the levels stopped changing for ``settle_s``, or ``max_wait_s`` after the
    rise began (damage that keeps creeping up)."""

    def __init__(self, settle_s: float, max_wait_s: float) -> None:
        self.settle_s = settle_s
        self.max_wait_s = max_wait_s
        self.reset()

    def reset(self) -> None:
        self.started_at: float | None = None
        self.changed_at: float | None = None
        self.levels: tuple[float, ...] | None = None

    def finished(self, levels: tuple[float, ...], ts: float) -> bool:
        """Feed the rising hit's levels at ``ts``; True once it is over."""
        if self.started_at is None or self.changed_at is None:
            self.started_at = self.changed_at = ts
        elif levels != self.levels:
            self.changed_at = ts
        self.levels = levels
        return ts - self.changed_at >= self.settle_s or ts - self.started_at >= self.max_wait_s


class DamageRule(EventRule):
    """Emits car_damage once per hit: a damage level rising, or a part coming off."""

    def __init__(self, settle_s: float = 0.5, max_wait_s: float = 2.0) -> None:
        self._areas = _areas()
        self._hit = HitTimer(settle_s, max_wait_s)

    def reset(self) -> None:
        for area in self._areas:
            area.baseline = None
        self._hit.reset()

    def on_rewind(self, to_game_time_s: float | None) -> None:
        # Keep the baselines: damage the rewind undid lowers them like a repair.
        self._hit.reset()

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        own = frame.own_car
        if own is None:
            return []
        levels = {area: level for area in self._areas if (level := area.level(own)) is not None}
        for area, level in levels.items():
            area.follow(level)
        rising = {area: inc for area, level in levels.items() if (inc := area.increase(level)) is not None}
        if not rising:
            self._hit.reset()  # a one-sample spike that fell back is not a hit
            return []
        if not self._hit.finished(tuple(levels.values()), frame.timestamp_s):
            return []
        self._hit.reset()
        for area in rising:
            area.baseline = levels[area]

        # The most severe yes/no area (engine failed, part off, overheating), else the largest rise.
        flags = [a for a in rising if a.is_flag]
        area = flags[0] if flags else max(rising, key=rising.__getitem__)
        return [self._event(frame, own, area, levels[area], rising[area])]

    @staticmethod
    def _event(frame: CanonicalFrame, own: OwnCarState, area: DamageArea, level: float,
               increase: float) -> EmittedEvent:
        payload: dict[str, Any] = {
            "area": area.name,
            "damage_pct": None if area.is_flag else round(level, 1),
            "increase_pct": None if area.is_flag else round(increase, 1),
            **{name: getattr(own, name) for name in DAMAGE_FIELDS},
        }
        step = "on" if area.is_flag else f"{level:.0f}"
        return EmittedEvent.from_catalog(
            EventType.CAR_DAMAGE,
            lap=own.current_lap,
            created_at=frame.timestamp_s,
            dedupe_key=f"car_damage:{area.name}:{step}",
            payload=payload,
        )
