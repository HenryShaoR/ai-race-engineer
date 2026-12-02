"""The microphone meter while the engineer is not running: ``racing-ptt meter --json`` on demand.

The page asks for a reading a few times a second; the first request starts the meter process and
it stops by itself once nobody has asked for a few seconds, so the microphone is only open while
someone is looking at the meter. Like the other audio tools it runs as a subprocess: the GUI never
imports the audio code.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from racing.gui.supervisor import child_env
from racing.gui.tools import _last_error_line

logger = logging.getLogger("racing.gui.meter")
IDLE_STOP_S = 5.0
RETRY_AFTER_S = 5.0  # after a failure (no microphone), wait before starting it again


class MicMeter:
    def __init__(self, argv: list[str], *, cwd: Path, idle_stop_s: float = IDLE_STOP_S,
                 retry_after_s: float = RETRY_AFTER_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.argv = argv
        self.cwd = cwd
        self.idle_stop_s = idle_stop_s
        self.retry_after_s = retry_after_s
        self._clock = clock
        self.reading: dict[str, Any] | None = None
        self.error: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._asked_at = 0.0
        self._failed_at: float | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def read(self) -> dict[str, Any]:
        """The latest reading, starting the meter if it is not running."""
        self._asked_at = self._clock()
        retry = self._failed_at is None or self._asked_at - self._failed_at >= self.retry_after_s
        if not self.running and retry:
            self.reading, self.error, self._failed_at = None, None, None
            self._task = asyncio.create_task(self._run(), name="mic-meter")
        return {"reading": self.reading, "error": self.error}

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        proc = await asyncio.create_subprocess_exec(
            *self.argv, cwd=str(self.cwd), env=child_env(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdout is not None and proc.stderr is not None
        try:
            while self._clock() - self._asked_at < self.idle_stop_s:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), 1.0)
                except TimeoutError:
                    continue
                if not line:
                    self.error = _last_error_line(await proc.stderr.read()) if await proc.wait() else "The meter stopped"
                    self._failed_at = self._clock()
                    return
                with contextlib.suppress(json.JSONDecodeError):
                    self.reading = json.loads(line)
        finally:
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()
