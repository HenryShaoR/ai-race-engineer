"""TyreWearRule: warns once as the most worn tyre nears, then reaches, the game's wear cliff."""

from __future__ import annotations

from enum import StrEnum

from racing.common.canonical import CanonicalFrame
from racing.common.events.catalog import EventType
from racing.common.games import GameRules, rules_for
from racing.common.tyre_sets import TyreSet
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule
from racing.sampler.rules.debounce import Debouncer


class WearStage(StrEnum):
    """Steps of tyre wear the driver hears about, mildest first."""

    APPROACHING = "approaching"  # past the warning share of the cliff
    AT_CLIFF = "at_cliff"

    def threshold_pct(self, rules: GameRules) -> float:
        return rules.tyre_warning_pct if self is WearStage.APPROACHING else rules.tyre_wear_cliff_pct


class TyreWearRule(EventRule):
    """Emits tyre_wear_warning once per stage and tyre set, debounced over a few samples."""

    def __init__(self, debounce_samples: int = 2) -> None:
        self._debounce: Debouncer[WearStage | None] = Debouncer(None, debounce_samples)
        self._announced: set[WearStage] = set()
        self._tyre_set: TyreSet | None = None
        self._reconcile_after_rewind = False

    def reset(self) -> None:
        self._announced.clear()
        self._debounce.drop_candidate()
        self._tyre_set = None
        self._reconcile_after_rewind = False

    def on_rewind(self, to_game_time_s: float | None) -> None:
        # Keep the stages announced; re-check them against the rewound wear.
        self._debounce.drop_candidate()
        self._reconcile_after_rewind = True

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        worn = frame.tyres.most_worn() if frame.tyres is not None else None
        current = TyreSet.of(frame.tyres)
        if worn is None or current is None:
            return []
        corner, wear = worn
        rules = rules_for(frame.session.game_id if frame.session is not None else None)
        if self._reconcile_after_rewind:
            # Back in time the wear already went past these stages and they were announced, also
            # when the rewind crossed a pit stop and the earlier set is back; the rest may fire again.
            self._announced = {s for s in WearStage if wear >= s.threshold_pct(rules)}
            self._tyre_set = current
            self._reconcile_after_rewind = False
        else:
            self._follow_tyre_set(current, wear, rules)

        crossed = [s for s in WearStage if wear >= s.threshold_pct(rules) and s not in self._announced]
        if not crossed:
            self._debounce.drop_candidate()
            return []
        stage = crossed[-1]  # the most severe stage reached
        if not self._debounce.confirmed(stage):
            return []
        self._debounce.drop_candidate()
        self._announced.update(crossed)

        return [
            EmittedEvent.from_catalog(
                EventType.TYRE_WEAR_WARNING,
                lap=frame.own_car.current_lap if frame.own_car is not None else None,
                created_at=frame.timestamp_s,
                dedupe_key=f"tyre_wear:{stage}",
                payload={
                    "stage": stage.value,
                    "corner": corner,
                    "wear_pct": round(wear, 2),
                    "cliff_pct": rules.tyre_wear_cliff_pct,
                    "compound": current.compound,
                    "age_laps": current.age_laps,
                },
            )
        ]

    def _follow_tyre_set(self, current: TyreSet, wear: float, rules: GameRules) -> None:
        """On a new set of tyres, the stages can be announced again: those its most worn tyre has
        not reached (with one tyre changed, an older one may still be past some)."""
        if self._tyre_set is not None and current.replaces(self._tyre_set):
            self._announced = {s for s in WearStage if wear >= s.threshold_pct(rules)}
            self._debounce.drop_candidate()
        self._tyre_set = current.known_from(self._tyre_set)
