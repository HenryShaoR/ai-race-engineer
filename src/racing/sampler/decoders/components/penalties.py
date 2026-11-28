"""Player penalty events in one shape for every game, and the per-session diffing they share.

Every game reports a new penalty as ``PENALTY_ISSUED`` with ``penalty``, ``infringement``,
``category`` (``PenaltyCategory``), ``summary``, ``is_player`` and ``lap``, plus game-specific
extras. A served drive-through or stop-and-go is ``DRIVE_THROUGH_SERVED`` / ``STOP_GO_SERVED``.
A disqualification is never "served".
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum
from typing import Any, Generic, TypeVar

from racing.common.canonical import NativeCode, NativeEvent

S = TypeVar("S")


class PenaltyCategory(StrEnum):
    PENALTY = "penalty"  # something the driver must serve
    WARNING = "warning"
    DISQUALIFICATION = "disqualification"
    LAP_INVALIDATED = "lap_invalidated"  # ACC: best lap removed
    OTHER = "other"


def penalty_issued(
    ts: float,
    *,
    penalty: str,
    infringement: str,
    category: PenaltyCategory | str,
    summary: str,
    lap: int | None,
    **extra: Any,
) -> NativeEvent:
    payload: dict[str, Any] = {
        "penalty": penalty,
        "infringement": infringement,
        "category": str(category),
        "summary": summary,
        **extra,
        "is_player": True,
        "lap": lap,
    }
    return NativeEvent(code=NativeCode.PENALTY_ISSUED, timestamp_s=ts, payload=payload)


def penalty_served(ts: float, *, drive_through: bool, **extra: Any) -> NativeEvent:
    code = NativeCode.DRIVE_THROUGH_SERVED if drive_through else NativeCode.STOP_GO_SERVED
    return NativeEvent(code=code, timestamp_s=ts, payload={**extra, "is_player": True})


class PenaltyTracker(ABC, Generic[S]):
    """Diffs the player's penalty state between updates.

    The first state of each session is only a baseline, so a restart's zeroed counters (or a
    penalty carried into a new session) raise nothing.
    """

    def __init__(self) -> None:
        self._uid: str | None = None
        self._prev: S | None = None

    def events(self, uid: str, state: S, ts: float) -> list[NativeEvent]:
        if uid != self._uid or self._prev is None:
            self._uid, self._prev = uid, state
            self.on_new_session()
            return []
        out = self.diff(self._prev, state, ts)
        self._prev = state
        return out

    def on_new_session(self) -> None:
        """Reset any per-session counters."""

    @abstractmethod
    def diff(self, prev: S, curr: S, ts: float) -> list[NativeEvent]: ...
