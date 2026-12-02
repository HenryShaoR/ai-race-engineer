"""The GUI's database access: one connection per profile, all work on one worker thread.

The GUI reads two databases: ``live`` (config ``db.path``, the race history) and ``replay``
(``gui.replay_db_path``, where replays started from the GUI go). Queries run on a single
executor thread so the event loop never blocks on SQLite, and each read is its own short
autocommit statement: a long-lived read transaction would stop WAL checkpoints.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

from racing.common.db import apply_migrations, connect_db
from racing.gui.settings import GuiSettings

T = TypeVar("T")
PROFILES = ("live", "replay")


class DbAccess:
    def __init__(self, settings: GuiSettings) -> None:
        self._settings = settings
        self._conns: dict[str, sqlite3.Connection] = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gui-db")
        self.profile = "live"

    @property
    def path(self):
        return self._settings.db_path(self.profile)

    def switch(self, profile: str) -> None:
        if profile not in PROFILES:
            raise ValueError(f"Unknown database profile '{profile}'; expected one of {list(PROFILES)}")
        self.profile = profile

    def _conn(self, profile: str) -> sqlite3.Connection:
        conn = self._conns.get(profile)
        if conn is None:
            conn = connect_db(self._settings.db_path(profile), busy_timeout_ms=self._settings.busy_timeout_ms)
            apply_migrations(conn)
            self._conns[profile] = conn
        return conn

    async def run(self, fn: Callable[[sqlite3.Connection], T], *, profile: str | None = None) -> T:
        """Run ``fn(conn)`` on the DB thread against the current (or the given) profile."""
        target = profile or self.profile
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: fn(self._conn(target)))

    def close(self) -> None:
        def _close_all() -> None:
            for conn in self._conns.values():
                conn.close()
            self._conns.clear()

        self._executor.submit(_close_all).result()
        self._executor.shutdown(wait=True)
