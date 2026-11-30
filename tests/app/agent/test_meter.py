"""The standalone mic meter (racing-ptt meter): level, noise floor, one JSON line per reading."""

from __future__ import annotations

import io
import json
import math
import struct

from racing.app.agent.audio.io import AudioInputStream
from racing.app.agent.audio.meter import LevelMeter, run_meter


def _tone(dbfs: float, samples: int = 1600) -> bytes:
    amp = 32768 * 10 ** (dbfs / 20) * math.sqrt(2)
    return b"".join(struct.pack("<h", int(amp * math.sin(i / 5))) for i in range(samples))


class _Stream(AudioInputStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.started = self.stopped = False

    def start(self) -> None:
        self.started = True

    def read_available(self) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""

    def stop(self) -> None:
        self.stopped = True


def test_the_noise_floor_ignores_speech() -> None:
    meter = LevelMeter()
    for _ in range(30):
        meter.feed(_tone(-60.0))
    for _ in range(10):  # two seconds of talking
        meter.feed(_tone(-20.0))
    assert meter.level_dbfs is not None and meter.level_dbfs > -22.0
    assert meter.ambient_dbfs is not None and meter.ambient_dbfs < -45.0
    meter.feed(b"")  # nothing read this time: the reading stays
    assert meter.level_dbfs > -22.0


def test_run_meter_prints_a_reading_per_period_and_releases_the_mic() -> None:
    stream = _Stream([_tone(-30.0), _tone(-30.0)])
    out = io.StringIO()
    now = [0.0]

    def sleep(s: float) -> None:
        now[0] += s

    run_meter(stream, min_rms_dbfs=-45.0, max_gate_dbfs=-26.0, out=out, duration_s=0.3, period_s=0.1,
              clock=lambda: now[0], sleep=sleep)
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert len(lines) == 3 and stream.started and stream.stopped
    assert abs(lines[0]["level_dbfs"] - -30.0) < 1.0
    assert lines[0]["min_rms_dbfs"] == -45.0 and lines[0]["max_gate_dbfs"] == -26.0
