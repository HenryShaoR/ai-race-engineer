"""TyreSet: tells when a different set of tyres is on the car.

The sampler's tyre-wear rule resets its warnings on a new set, and the harness's wear rate
starts its stint there, so both use this one signal.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from racing.common.canonical import TyresState

# A drop in the most worn corner's wear larger than this means fresh tyres were fitted.
NEW_SET_WEAR_DROP_PCT = 5.0


@dataclass(frozen=True)
class TyreSet:
    """The set on the car at one moment: its compound, age and most worn corner's wear."""

    compound: str | None
    age_laps: int | None
    max_wear_pct: float

    @classmethod
    def of(cls, tyres: TyresState | None) -> TyreSet | None:
        """The set ``tyres`` describe, or None when no corner reports wear."""
        worn = tyres.most_worn() if tyres is not None else None
        if worn is None:
            return None
        return cls(tyres.visual_compound or tyres.compound, tyres.age_laps, worn[1])

    def replaces(self, earlier: TyreSet) -> bool:
        """True when this is a different set from ``earlier``: another compound, younger
        tyres, or wear that fell by more than NEW_SET_WEAR_DROP_PCT."""
        return (
            (self.compound is not None and earlier.compound is not None and self.compound != earlier.compound)
            or (self.age_laps is not None and earlier.age_laps is not None and self.age_laps < earlier.age_laps)
            or self.max_wear_pct < earlier.max_wear_pct - NEW_SET_WEAR_DROP_PCT
        )

    def known_from(self, other: TyreSet | None) -> TyreSet:
        """This set, with a compound or age it does not report taken from ``other``."""
        if other is None:
            return self
        return replace(
            self,
            compound=self.compound if self.compound is not None else other.compound,
            age_laps=self.age_laps if self.age_laps is not None else other.age_laps,
        )
