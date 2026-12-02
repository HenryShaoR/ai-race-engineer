"""Pit exit names the corners that got a fresh tyre when not all four did (LMU, rF2, AMS2)."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame, OwnCarState, SessionState, TyreCorner, TyresState, combine_compounds
from racing.sampler.context import ContextTracker
from racing.sampler.rules.pit import PitRule


def _frame(ts: float, in_pits: bool, corners: list[tuple[str, float]]) -> CanonicalFrame:
    names = ("fl", "fr", "rl", "rr")
    tyres = TyresState(compound=combine_compounds(*(c for c, _ in corners)),
                       **{n: TyreCorner(compound=c, wear_pct=w) for n, (c, w) in zip(names, corners, strict=True)})
    return CanonicalFrame(timestamp_s=ts, session=SessionState(game_id="lmu", session_uid="1"),
                          own_car=OwnCarState(current_lap=5, position=3, in_pits=in_pits), tyres=tyres)


def _exit(before: list[tuple[str, float]], after: list[tuple[str, float]]) -> dict:
    rule, tracker = PitRule(), ContextTracker()
    events = []
    for ts, in_pits, corners in ((0.0, False, before), (1.0, True, before), (2.0, True, after), (3.0, False, after)):
        f = _frame(ts, in_pits, corners)
        events += rule.observe(f, tracker.update(f))
    (pit_exit,) = [e for e in events if e.event_type == "pit_exit"]
    return pit_exit.payload


WORN = [("Soft", 20.0), ("Soft", 15.0), ("Soft", 30.0), ("Soft", 12.0)]


def test_one_fresh_tyre_of_the_same_compound() -> None:
    payload = _exit(WORN, [("Soft", 0.0), ("Soft", 15.0), ("Soft", 30.0), ("Soft", 12.0)])
    assert payload["tyre_changed"] is True and payload["tyres_changed_corners"] == ["fl"]


def test_a_full_set_does_not_list_corners() -> None:
    payload = _exit(WORN, [("Medium", 0.0)] * 4)
    assert payload["tyre_changed"] is True and "tyres_changed_corners" not in payload


def test_no_tyres_changed() -> None:
    payload = _exit(WORN, WORN)
    assert payload["tyre_changed"] is False and "tyres_changed_corners" not in payload
