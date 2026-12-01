"""Penalty vocabulary shared by the sampler (which writes penalty payloads) and the app (which reads them).

A ``penalty_issued`` payload carries ``category`` (a ``PenaltyCategory``) and ``penalty`` (a
``PenaltyKind`` for the kinds the app acts on, or a game's own name for the rest, e.g. F1's
``grid_penalty``). ``penalty_served`` carries the ``PenaltyKind`` that was served.
"""

from __future__ import annotations

from enum import StrEnum


class PenaltyCategory(StrEnum):
    PENALTY = "penalty"  # something the driver must serve
    WARNING = "warning"
    DISQUALIFICATION = "disqualification"
    LAP_INVALIDATED = "lap_invalidated"  # ACC: best lap removed
    REMINDER = "reminder"  # F1: a penalty still to serve
    RETIREMENT = "retirement"
    OTHER = "other"

    @property
    def is_binding(self) -> bool:
        """Must be served or changes the result (a penalty or a disqualification)."""
        return self in (PenaltyCategory.PENALTY, PenaltyCategory.DISQUALIFICATION)


class PenaltyKind(StrEnum):
    DRIVE_THROUGH = "drive_through"
    STOP_GO = "stop_go"
    TIME_PENALTY = "time_penalty"
    PENDING_PENALTY = "pending_penalty"  # rF2/LMU: pending, kind unknown
    SERVED_WHILE_STOPPED = "served_while_stopped"  # rF2/LMU: served in the box, kind unknown
    DISQUALIFIED = "disqualified"
    WARNING = "warning"
    TRACK_LIMITS_WARNING = "track_limits_warning"


def penalty_category(value: object) -> PenaltyCategory | None:
    """The payload's ``category`` as a ``PenaltyCategory``, or None when missing or unknown."""
    try:
        return PenaltyCategory(str(value))
    except ValueError:
        return None
