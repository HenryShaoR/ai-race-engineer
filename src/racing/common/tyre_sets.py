"""TyreSet: tells when a different set of tyres is on the car.

The sampler's tyre-wear rule resets its warnings on a new set, and the harness's wear rate
starts its stint there, so both use this one signal.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from racing.common.canonical import TyresState
from racing.common.units import CORNERS

# A drop in the most worn corner's wear larger than this means fresh tyres were fitted.
NEW_SET_WEAR_DROP_PCT = 5.0


@dataclass(frozen=True)
class TyreSet:
    """The set on the car at one moment: its compound, age, most worn corner's wear, and each
    corner's (compound, wear) where the game reports them (one tyre can be changed on its own)."""

    compound: str | None
    age_laps: int | None
    max_wear_pct: float
    corners: tuple[tuple[str | None, float | None], ...] = ()

    @classmethod
    def of(cls, tyres: TyresState | None) -> TyreSet | None:
        """The set ``tyres`` describe, or None when no corner reports wear."""
        if tyres is None:
            return None
        worn = tyres.most_worn()
        if worn is None:
            return None
        corners = tuple((getattr(tyres, c).compound, getattr(tyres, c).wear_pct) for c in CORNERS)
        return cls(tyres.visual_compound or tyres.compound, tyres.age_laps, worn.wear_pct, corners)

    def replaces(self, earlier: TyreSet) -> bool:
        """True when this is a different set from ``earlier``: another compound, younger tyres,
        or a corner whose compound changed or whose wear fell by more than NEW_SET_WEAR_DROP_PCT."""
        return (
            (self.compound is not None and earlier.compound is not None and self.compound != earlier.compound)
            or (self.age_laps is not None and earlier.age_laps is not None and self.age_laps < earlier.age_laps)
            or self.max_wear_pct < earlier.max_wear_pct - NEW_SET_WEAR_DROP_PCT
            or bool(self.changed_corners(earlier))
        )

    def changed_corners(self, earlier: TyreSet) -> list[str]:
        """The corners fitted with a fresh tyre since ``earlier`` (a different compound, or wear that fell)."""
        if len(self.corners) != len(CORNERS) or len(earlier.corners) != len(CORNERS):
            return []
        return [
            name
            for name, (compound, wear), (was_compound, was_wear) in zip(CORNERS, self.corners, earlier.corners, strict=True)
            if (compound is not None and was_compound is not None and compound != was_compound)
            or (wear is not None and was_wear is not None and wear < was_wear - NEW_SET_WEAR_DROP_PCT)
        ]

    def known_from(self, other: TyreSet | None) -> TyreSet:
        """This set, with a compound or age it does not report taken from ``other``."""
        if other is None:
            return self
        return replace(
            self,
            compound=self.compound if self.compound is not None else other.compound,
            age_laps=self.age_laps if self.age_laps is not None else other.age_laps,
        )
