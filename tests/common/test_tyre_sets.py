"""TyreSet: the new-tyre-set signal shared by the wear rule and the wear rate."""

from __future__ import annotations

import pytest

from racing.common.canonical import TyreCorner, TyresState
from racing.common.tyre_sets import TyreSet


def _tyres(fl: float | None = 20.0, rr: float | None = 30.0, **kw: object) -> TyresState:
    return TyresState(fl=TyreCorner(wear_pct=fl), rr=TyreCorner(wear_pct=rr), **kw)


def test_most_worn_corner() -> None:
    assert _tyres().most_worn() == ("rr", 30.0)
    assert _tyres(fl=None, rr=None).most_worn() is None


def test_of_prefers_the_visual_compound() -> None:
    assert TyreSet.of(_tyres(compound="C3", visual_compound="soft", age_laps=4)) == TyreSet("soft", 4, 30.0)
    assert TyreSet.of(_tyres(compound="C3")) == TyreSet("C3", None, 30.0)
    assert TyreSet.of(_tyres(fl=None, rr=None)) is None
    assert TyreSet.of(None) is None


@pytest.mark.parametrize(
    ("later", "replaces"),
    [
        (TyreSet("soft", 6, 31.0), False),  # same set, a bit more worn
        (TyreSet("soft", 6, 26.0), False),  # wear noise within 5 points
        (TyreSet("soft", 6, 24.0), True),  # wear fell by more than 5 points
        (TyreSet("soft", 0, 31.0), True),  # younger tyres
        (TyreSet("medium", 6, 31.0), True),  # another compound
        (TyreSet(None, None, 31.0), False),  # nothing known beyond wear
    ],
)
def test_replaces(later: TyreSet, replaces: bool) -> None:
    assert later.replaces(TyreSet("soft", 5, 30.0)) is replaces


def test_known_from_fills_what_a_sample_does_not_report() -> None:
    earlier = TyreSet("soft", 5, 30.0)
    assert TyreSet(None, None, 31.0).known_from(earlier) == TyreSet("soft", 5, 31.0)
    assert TyreSet("hard", 0, 1.0).known_from(earlier) == TyreSet("hard", 0, 1.0)
    assert TyreSet(None, None, 1.0).known_from(None) == TyreSet(None, None, 1.0)
