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


def _event(event_type: str, **payload: object) -> EventRecord:
    return EventRecord(id=1, session_id=1, type=event_type, priority=1, lap=3, created_at=0.0, payload=payload)


@pytest.mark.parametrize(("event", "clip"), [
    (_event("safety_car", status="full", active=True), "safety_car"),
    (_event("safety_car", status="vsc", active=True), "virtual_safety_car"),
    (_event("safety_car", status="ending", previous="full"), "safety_car_ending"),
    (_event("safety_car", status="ending", previous="vsc"), "virtual_safety_car_ending"),
    (_event("green_flag", cleared="formation", race_start=True), "race_start"),
    (_event("green_flag", cleared="safety_car", restart=True), "race_start"),
    (_event("green_flag", cleared="yellow"), "green_flag"),
    (_event("yellow_flag", sector=2), "yellow_flag"),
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
    vsc = lib.clip_for_event(_event("safety_car", status="vsc"))
    assert vsc.pcm_bytes == lib.get_clip("virtual_safety_car").pcm_bytes
    assert lib.describe_event(_event("safety_car", status="vsc")) == DEFAULT_CALLOUT_PHRASES["virtual_safety_car"]


def test_the_clips_of_a_policy_are_its_types_and_their_variants() -> None:
    assert callout_clips({"safety_car"}) == [
        "safety_car", "safety_car_ending", "virtual_safety_car", "virtual_safety_car_ending",
    ]
