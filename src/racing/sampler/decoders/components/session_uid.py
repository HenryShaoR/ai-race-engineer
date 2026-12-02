"""SessionUidTracker: a stable session_uid for games whose telemetry has none.

The uid changes when the session key (track, car, session type, ...) changes or when the game
restarts the same session. What counts as a restart differs per game, so subclasses implement
``is_restart`` (and ``observe`` to remember what it compares against). The start timestamp
is part of the hash, so the same track and car on another day get another uid.
"""

from __future__ import annotations

import hashlib
from typing import Any, Generic, TypeVar

P = TypeVar("P")
Key = tuple[Any, ...]


class SessionUidTracker(Generic[P]):
    """Base tracker; ``P`` is the per-frame progress a subclass uses to detect a restart."""

    def __init__(self, game_id: str) -> None:
        self.game_id = game_id
        self.uid: str | None = None
        self._key: Key | None = None

    def update(self, key: Key, progress: P, ts: float) -> str:
        restarted = key == self._key and self.is_restart(progress)
        changed = key != self._key and not (self._key is not None and self.continues(self._key, key))
        if self.uid is None or changed or restarted:
            raw = "|".join(str(k) for k in (self.game_id, *key, f"{ts:.3f}"))
            self.uid = hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
        self._key = key
        self.observe(progress)
        return self.uid

    def is_restart(self, progress: P) -> bool:
        """True when ``progress`` shows the same session started again."""
        return False

    def continues(self, old: Key, new: Key) -> bool:
        """True when a key change is still the same session (e.g. formation lap -> race)."""
        return False

    def observe(self, progress: P) -> None:
        """Remember ``progress`` for the next ``is_restart``."""
