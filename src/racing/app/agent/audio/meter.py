"""A microphone level meter for setting up push-to-talk when the engineer is not running.

``racing-ptt meter --json`` prints one JSON line per period: the smoothed level, an estimate of
the background noise and the speech thresholds from config, the same numbers the running
engineer publishes, so the GUI shows one meter either way.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import TextIO

from racing.app.agent.audio.io import AudioInputStream
from racing.app.agent.audio.ptt import _pcm_dbfs


class LevelMeter:
    """Smoothed level, and a noise floor that falls quickly and rises slowly (speech barely moves it)."""

    def __init__(self) -> None:
        self.level_dbfs: float | None = None
        self.ambient_dbfs: float | None = None

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        dbfs = _pcm_dbfs(chunk)
        self.level_dbfs = dbfs if self.level_dbfs is None else 0.6 * self.level_dbfs + 0.4 * dbfs
        if self.ambient_dbfs is None:
            self.ambient_dbfs = dbfs
        else:
            k = 0.2 if dbfs < self.ambient_dbfs else 0.02
            self.ambient_dbfs = (1 - k) * self.ambient_dbfs + k * dbfs


def run_meter(stream: AudioInputStream, *, min_rms_dbfs: float, max_gate_dbfs: float, out: TextIO,
              duration_s: float = 0.0, period_s: float = 0.1, clock: Callable[[], float] = time.monotonic,
              sleep: Callable[[float], None] = time.sleep) -> None:
    """Print a reading every ``period_s`` until ``duration_s`` passes (0: until interrupted)."""
    meter = LevelMeter()
    start = clock()
    stream.start()
    try:
        while duration_s <= 0 or clock() - start < duration_s:
            sleep(period_s)
            meter.feed(stream.read_available())
            reading = {
                "level_dbfs": None if meter.level_dbfs is None else round(meter.level_dbfs, 1),
                "ambient_dbfs": None if meter.ambient_dbfs is None else round(meter.ambient_dbfs, 1),
                "min_rms_dbfs": min_rms_dbfs,
                "max_gate_dbfs": max_gate_dbfs,
            }
            out.write(json.dumps(reading) + "\n")
            out.flush()
    finally:
        stream.stop()
