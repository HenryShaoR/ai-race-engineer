"""Debouncer: a state is accepted after N consecutive samples."""

from __future__ import annotations

from racing.sampler.rules.debounce import Change, Debouncer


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
