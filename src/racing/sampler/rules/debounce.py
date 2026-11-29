"""Debouncer and Hold: accept a new state only after several samples in a row, or after it held for a time."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class Change(Generic[T]):
    previous: T
    current: T


class Debouncer(Generic[T]):
    """Holds the accepted (``active``) state and counts a candidate replacing it."""

    def __init__(self, initial: T, samples: int) -> None:
        self.initial = initial
        self.samples = max(1, int(samples))
        self.reset()

    def reset(self) -> None:
        self.active: T = self.initial
        self.candidate: T | None = None
        self.streak = 0

    def confirmed(self, value: T) -> bool:
        """Count ``value`` as the candidate; True once it was seen ``samples`` times in a row."""
        if value == self.candidate:
            self.streak += 1
        else:
            self.candidate = value
            self.streak = 1
        return self.streak >= self.samples

    def drop_candidate(self) -> None:
        self.candidate = None
        self.streak = 0

    def observe(self, value: T) -> Change[T] | None:
        """Feed one sample; returns the change when ``value`` becomes the active state."""
        if value == self.active:
            self.drop_candidate()
            return None
        if not self.confirmed(value):
            return None
        change = Change(self.active, value)
        self.active = value
        self.drop_candidate()
        return change


class Hold(Generic[T]):
    """Accepts a new state once it has held for ``hold_s`` seconds; the first value seen is the
    starting state, not a change."""

    def __init__(self, hold_s: float) -> None:
        self.hold_s = max(0.0, float(hold_s))
        self.reset()

    def reset(self) -> None:
        self.active: T | None = None
        self.candidate: T | None = None
        self.since: float | None = None

    def observe(self, value: T, ts: float) -> Change[T] | None:
        """Feed one sample at time ``ts``; returns the change once ``value`` has held long enough."""
        if self.active is None:
            self.active = value
            return None
        if value == self.active:
            self.candidate = self.since = None
            return None
        if value != self.candidate or self.since is None:
            self.candidate, self.since = value, ts
        if ts - self.since < self.hold_s:
            return None
        change = Change(self.active, value)
        self.active = value
        self.candidate = self.since = None
        return change
