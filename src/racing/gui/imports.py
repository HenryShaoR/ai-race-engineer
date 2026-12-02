"""Importing a recording into the replay database: the sampler, as fast as it can, at recorded time.

The import is a one-shot sampler process separate from the supervised one, so it can run while
the sampler records a live race (that writes the other database). One import at a time.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from enum import StrEnum
from pathlib import Path
from typing import Any

from racing.gui.supervisor import child_env
from racing.gui.tools import _last_error_line


class ImportState(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ImportBusyError(RuntimeError):
    """An import is already running."""


class RecordingImport:
    def __init__(self, *, python_exe: str, cwd: Path) -> None:
        self.python_exe = python_exe
        self.cwd = cwd
        self.state = ImportState.IDLE
        self.recording: str | None = None
        self.error: str | None = None
        self.finished_at: float | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self.state is ImportState.RUNNING

    def info(self) -> dict[str, Any]:
        return {"state": self.state, "recording": self.recording, "error": self.error, "finished_at": self.finished_at}

    def argv(self, recording: Path, db: Path) -> list[str]:
        return [self.python_exe, "-m", "racing.sampler.main", "--db", str(db), "--replay", str(recording),
                "--speed", "0", "--recorded-time", "--new-sessions"]

    def start(self, recording: Path, db: Path) -> None:
        if self.running:
            raise ImportBusyError(f"Already importing {self.recording}")
        self.state, self.recording, self.error, self.finished_at = ImportState.RUNNING, recording.name, None, None
        self._task = asyncio.create_task(self._run(self.argv(recording, db)), name="import-recording")

    async def _run(self, argv: list[str]) -> None:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(self.cwd), env=child_env(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await proc.communicate()  # drains stderr so a chatty import never blocks on it
        except asyncio.CancelledError:
            proc.terminate()
            await proc.wait()
            raise
        self.error = _last_error_line(err) if proc.returncode else None
        self.state = ImportState.FAILED if proc.returncode else ImportState.DONE
        self.finished_at = time.time()

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
