"""DamageRule: announces new damage to the player's car, once per hit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from racing.common.canonical import CanonicalFrame, OwnCarState
from racing.common.events.catalog import EventType
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.rules.debounce import Debouncer

# A damage percentage must rise this much above the last announced level to be new damage.
MIN_DAMAGE_INCREASE_PCT = 5.0

# OwnCarState fields the payload reports, whatever the area.
DAMAGE_FIELDS = (
    "aero_damage_pct", "engine_damage_pct", "suspension_damage_pct", "part_detached", "engine_overheating",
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
    pct = MIN_DAMAGE_INCREASE_PCT
    return (
        DamageArea("detached", "part_detached", 1.0, is_flag=True),
        DamageArea("overheating", "engine_overheating", 1.0, is_flag=True),
        DamageArea("aero", "aero_damage_pct", pct),
        DamageArea("engine", "engine_damage_pct", pct),
        DamageArea("suspension", "suspension_damage_pct", pct),
    )


class DamageRule(EventRule):
    """Emits car_damage when a damage level rises or a part comes off, debounced over samples."""

    def __init__(self, debounce_samples: int = 2) -> None:
        self._areas = _areas()
        self._debounce: Debouncer[tuple[str, ...] | None] = Debouncer(None, debounce_samples)

    def reset(self) -> None:
        for area in self._areas:
            area.baseline = None
        self._debounce.drop_candidate()

    def on_rewind(self, to_game_time_s: float | None) -> None:
        # Keep the baselines: damage the rewind undid lowers them like a repair.
        self._debounce.drop_candidate()

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        own = frame.own_car
        if own is None:
            return []
        levels = {area: level for area in self._areas if (level := area.level(own)) is not None}
        for area, level in levels.items():
            area.follow(level)
        rising = {area: inc for area, level in levels.items() if (inc := area.increase(level)) is not None}
        if not rising:
            self._debounce.drop_candidate()
            return []
        if not self._debounce.confirmed(tuple(area.name for area in rising)):
            return []
        self._debounce.drop_candidate()
        for area in rising:
            area.baseline = levels[area]

        # A part off or overheating comes first, then the largest rise.
        area = max(rising, key=lambda a: (a.is_flag, rising[a]))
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
