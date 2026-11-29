"""Debouncer: a state is accepted after N consecutive samples."""

from __future__ import annotations

from racing.sampler.rules.debounce import Change, Debouncer, Hold


def test_change_needs_consecutive_samples() -> None:
    d = Debouncer("none", samples=2)
    assert d.observe("yellow") is None
    assert d.observe("yellow") == Change("none", "yellow")
    assert d.active == "yellow"


def test_interrupted_candidate_starts_over() -> None:
    d = Debouncer("none", samples=2)
    d.observe("yellow")
    d.observe("green")
    assert d.observe("yellow") is None  # streak restarted
    assert d.observe("yellow") == Change("none", "yellow")


def test_returning_to_the_active_state_drops_the_candidate() -> None:
    d = Debouncer("none", samples=2)
    d.observe("yellow")
    d.observe("none")
    assert (d.candidate, d.streak) == (None, 0)


def test_hold_accepts_a_state_after_it_held_long_enough() -> None:
    h: Hold[str] = Hold(hold_s=20.0)
    assert h.observe("dry", 0.0) is None  # the starting state
    assert h.observe("wet", 1.0) is None
    assert h.observe("wet", 20.9) is None
    assert h.observe("wet", 21.0) == Change("dry", "wet")
    assert h.observe("wet", 50.0) is None


def test_hold_restarts_when_the_candidate_changes_or_returns() -> None:
    h: Hold[str] = Hold(hold_s=10.0)
    h.observe("dry", 0.0)
    h.observe("wet", 1.0)
    h.observe("dry", 5.0)
    assert h.observe("wet", 12.0) is None  # started again at 12
    h.observe("heavy", 15.0)
    assert h.observe("heavy", 25.0) == Change("dry", "heavy")
    h.reset()
    assert h.observe("wet", 30.0) is None
