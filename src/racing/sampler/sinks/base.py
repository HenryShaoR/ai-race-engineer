"""Base Sink interface and transactional WriteBatch."""

from __future__ import annotations

from abc import ABC, abstractmethod
import sqlite3
from typing import Any

from racing.common.canonical import CanonicalFrame
from racing.sampler.context import FrameContext


class WriteBatch:
    """Collects SQLite writes across sinks to commit in one atomic transaction per tick."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    def add(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        """Append a parameterised SQL statement to the batch."""
        self.statements.append((sql, params))

    def __len__(self) -> int:
        return len(self.statements)

    def commit(self, conn: sqlite3.Connection) -> int:
        """Execute all queued statements inside one transaction and return statement count."""
        if not self.statements:
            return 0
        with conn:
            for sql, params in self.statements:
                conn.execute(sql, params)
        return len(self.statements)


class Sink(ABC):
    """Game-agnostic consumer of CanonicalFrame ticks."""

    @abstractmethod
    def on_frame(
        self,
        frame: CanonicalFrame,
        ctx: FrameContext,
        batch: WriteBatch,
    ) -> None:
        """Queue SQLite operations for this tick onto batch."""
