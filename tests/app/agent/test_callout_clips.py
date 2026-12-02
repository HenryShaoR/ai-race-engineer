"""Which clip an event plays: safety car phases and restarts have their own."""

from __future__ import annotations

from pathlib import Path

import pytest

from racing.app.agent.audio.callouts import (
    CALLOUT_CLIPS,
    DEFAULT_CALLOUT_PHRASES,
    CalloutLibrary,
    callout_clips,
    callout_event,
    clip_key,
)
from racing.app.harness import EventRecord
from tests.support.events import event_record


@pytest.mark.parametrize(("event", "clip"), [
    (event_record("safety_car", payload={"status": "sc", "active": True}), "safety_car"),
    (event_record("safety_car", payload={"status": "vsc", "active": True}), "virtual_safety_car"),
    (event_record("safety_car", payload={"status": "sc", "ending": True}), "safety_car_ending"),
    (event_record("safety_car", payload={"status": "vsc", "ending": True}), "virtual_safety_car_ending"),
    (event_record("green_flag", payload={"cleared": "formation", "race_start": True}), "race_start"),
    (event_record("green_flag", payload={"cleared": "sc", "restart": True}), "race_start"),
    (event_record("green_flag", payload={"cleared": "yellow"}), "green_flag"),
    (event_record("yellow_flag", payload={"sector": 2}), "yellow_flag"),
])
def test_clip_key(event: EventRecord, clip: str) -> None:
    assert clip_key(event) == clip


def test_every_clip_has_a_phrase_and_its_event_plays_it() -> None:
    for clip in CALLOUT_CLIPS:
        assert DEFAULT_CALLOUT_PHRASES[clip]
        assert clip_key(callout_event(clip, created_at=0.0)) == clip


def test_a_vsc_without_its_wav_never_plays_the_safety_car_clip(tmp_path: Path) -> None:
    lib = CalloutLibrary(tmp_path)
    (tmp_path / "safety_car.wav").write_bytes(b"not read")  # would fail to load if it were used
    vsc = lib.clip_for_event(event_record("safety_car", payload={"status": "vsc"}))
    assert vsc.pcm_bytes == lib.get_clip("virtual_safety_car").pcm_bytes
    assert lib.describe_event(event_record("safety_car", payload={"status": "vsc"})) == DEFAULT_CALLOUT_PHRASES["virtual_safety_car"]


def test_the_clips_of_a_policy_are_its_types_and_their_variants() -> None:
    assert callout_clips({"safety_car"}) == [
        "safety_car", "safety_car_ending", "virtual_safety_car", "virtual_safety_car_ending",
    ]
