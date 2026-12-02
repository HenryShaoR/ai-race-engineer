"""FrameOverride: decoding logic the declarative field map cannot express.

An override sets canonical fields from the tick's parsed view (several fields at once, values
that need state across ticks, or fields that must be able to become None). It declares:

- ``channels``: the slot channels whose update triggers it;
- ``provides``: the canonical fields it sets. They count as native capabilities, and their
  domains' freshness follows the triggering channels;
- ``freshness``: which channels refresh which domains, when that is not simply every provided
  domain from every trigger channel (``{}`` for an override that sets freshness itself).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any, ClassVar, Generic, TypeVar

from racing.common.canonical import CanonicalFrame
from racing.sampler.buffers.base import RawSnapshot

V = TypeVar("V")


class FrameOverride(ABC, Generic[V]):
    """One override; ``V`` is the game's parsed view type."""

    channels: ClassVar[frozenset[str]] = frozenset()
    provides: ClassVar[tuple[str, ...]] = ()
    freshness: ClassVar[Mapping[str, tuple[str, ...]] | None] = None  # None: derived

    def triggered_by(self, changed: set[str]) -> bool:
        return bool(self.channels & changed)

    def applies(self, view: V) -> bool:
        """False to skip this tick (e.g. the game has not loaded a session yet)."""
        return True

    @abstractmethod
    def apply(self, view: V, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        """Set this override's fields on ``frame``."""


def domains(fields: tuple[str, ...]) -> set[str]:
    return {f.split(".", 1)[0] for f in fields}


def freshness_channels(overrides: list[FrameOverride[Any]]) -> dict[str, tuple[str, ...]]:
    """Domain -> channels whose update refreshes it, from the overrides' declarations."""
    out: dict[str, set[str]] = {}
    for override in overrides:
        declared = override.freshness
        if declared is None:
            declared = {domain: tuple(override.channels) for domain in domains(override.provides)}
        for domain, channels in declared.items():
            out.setdefault(domain, set()).update(channels)
    return {d: tuple(sorted(chs)) for d, chs in out.items()}
