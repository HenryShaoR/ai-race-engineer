"""car_damage callouts: an engine failure has its own line and clip, falling back to car_damage."""

from __future__ import annotations

from racing.app.agent.audio.callouts import CalloutLibrary, clip_key
from racing.app.agent.audio.player import AudioFrame
from racing.app.harness import EventRecord


def _damage(area: str) -> EventRecord:
    return EventRecord(id=1, session_id=1, type="car_damage", priority=2, lap=3, created_at=10.0,
                       valid_until=35.0, dedupe_key=None, payload={"area": area}, critical=True)


def _frame(value: int) -> AudioFrame:
    return AudioFrame(pcm_bytes=bytes([value]) * 4, sample_rate_hz=16000, channels=1, sample_width_bytes=2)


def test_engine_failure_has_its_own_line() -> None:
    lib = CalloutLibrary(callouts_dir=None)
    assert clip_key(_damage("engine_failed")) == "engine_failure"
    assert clip_key(_damage("aero")) == "car_damage"
    assert "Engine failure" in lib.describe_event(_damage("engine_failed"))
    assert lib.describe_event(_damage("suspension")) == "Car damage detected."


def test_engine_failure_plays_the_car_damage_clip_until_its_own_exists() -> None:
    damage, engine = _frame(1), _frame(2)
    assert CalloutLibrary(callouts_dir=None, clips={"car_damage": damage}).clip_for_event(
        _damage("engine_failed")) == damage
    lib = CalloutLibrary(callouts_dir=None, clips={"car_damage": damage, "engine_failure": engine})
    assert lib.clip_for_event(_damage("engine_failed")) == engine
