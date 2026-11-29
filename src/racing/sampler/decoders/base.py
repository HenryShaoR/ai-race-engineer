"""Base GameDecoder interface."""

from __future__ import annotations

from abc import ABC, abstractmethod

from racing.common.canonical import CanonicalFrame, Provenance
from racing.sampler.buffers.base import RawSnapshot


class GameDecoder(ABC):
    """Translates raw telemetry snapshots into canonical frames with explicit capabilities."""

    game_id: str

    @abstractmethod
    def capabilities(self) -> dict[str, Provenance]:
        """Return declared Provenance for every canonical field path."""

    @abstractmethod
    def decode(self, raw: RawSnapshot) -> CanonicalFrame:
        """Decode one RawSnapshot into a CanonicalFrame."""
