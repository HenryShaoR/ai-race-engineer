"""Fixed event callout clips, WAV loader, alert tones, and deterministic offline fallbacks."""

from __future__ import annotations

import hashlib
import logging
import wave
from collections.abc import Collection, Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any

import numpy as np

from racing.app.agent.audio.player import AudioFrame
from racing.app.harness import EventRecord
from racing.common.canonical import SafetyCarStatus
from racing.common.events.catalog import EventType, Response, types_with
from racing.common.units import ms_to_s

logger = logging.getLogger("racing.app.agent.callouts")

FIXED_CALLOUT_EVENT_TYPES: frozenset[str] = types_with(Response.CALLOUT)

class CalloutVariant(StrEnum):
    """A clip for one phase of a callout event (the event type itself names its main clip)."""

    RACE_START = "race_start"  # green flag at the start or a restart
    VIRTUAL_SAFETY_CAR = "virtual_safety_car"
    SAFETY_CAR_ENDING = "safety_car_ending"
    VIRTUAL_SAFETY_CAR_ENDING = "virtual_safety_car_ending"


DEFAULT_CALLOUT_PHRASES: dict[str, str] = {
    EventType.RED_FLAG: "Red flag, red flag. Session stopped.",
    EventType.TELEMETRY_LOST: "Warning, telemetry stream lost.",
    EventType.YELLOW_FLAG: "Yellow flag ahead, watch your speed.",
    EventType.GREEN_FLAG: "Green flag, track is clear.",
    EventType.SAFETY_CAR: "Safety car, safety car. Stay above your delta.",
    CalloutVariant.VIRTUAL_SAFETY_CAR: "Virtual safety car deployed. Stay above your delta.",
    CalloutVariant.SAFETY_CAR_ENDING: "Safety car in this lap. Get ready for the restart.",
    CalloutVariant.VIRTUAL_SAFETY_CAR_ENDING: "VSC ending. Get ready to go.",
    EventType.LOW_FUEL: "Low fuel warning, manage fuel.",
    EventType.CAR_DAMAGE: "Car damage detected.",
    EventType.BLUE_FLAG: "Blue flag, let the car behind through.",
    EventType.LAST_LAP: "White flag, last lap. Bring it home.",
    EventType.BLACK_FLAG: "Black flag, black flag. Box this lap.",
    EventType.ORANGE_FLAG: "Meatball flag, mechanical problem. Box to repair.",
    CalloutVariant.RACE_START: "Green flag, green flag. We're racing.",  # the start and every restart
}

# Every callout clip: the event it announces, as (event type, the payload that picks this clip).
# A fixed-callout event type has its own clip; some have variants for a phase of the event.
CALLOUT_CLIPS: dict[str, tuple[str, dict[str, Any]]] = {
    **{t: (t, {}) for t in FIXED_CALLOUT_EVENT_TYPES},
    CalloutVariant.RACE_START: (EventType.GREEN_FLAG.value, {"race_start": True}),
    CalloutVariant.VIRTUAL_SAFETY_CAR: (EventType.SAFETY_CAR.value, {"status": SafetyCarStatus.VIRTUAL.value, "active": True}),
    CalloutVariant.SAFETY_CAR_ENDING: (
        EventType.SAFETY_CAR.value, {"status": SafetyCarStatus.FULL.value, "ending": True, "active": True}
    ),
    CalloutVariant.VIRTUAL_SAFETY_CAR_ENDING: (
        EventType.SAFETY_CAR.value, {"status": SafetyCarStatus.VIRTUAL.value, "ending": True, "active": True}
    ),
}

# A variant whose WAV is missing plays this clip instead (it says the same thing). Others play their
# own tone: a VSC must never be announced as "Safety car deployed".
VARIANT_CLIP_FALLBACKS: dict[str, str] = {
    CalloutVariant.RACE_START: EventType.GREEN_FLAG,
}


def clip_key(event: EventRecord) -> str:
    """Clip name for an event: a variant such as ``race_start`` or the event type itself."""
    payload = event.payload
    if event.type == EventType.GREEN_FLAG and (payload.get("race_start") or payload.get("restart")):
        return CalloutVariant.RACE_START
    if event.type == EventType.SAFETY_CAR:
        vsc = payload.get("status") == SafetyCarStatus.VIRTUAL
        if payload.get("ending") is True:
            return CalloutVariant.VIRTUAL_SAFETY_CAR_ENDING if vsc else CalloutVariant.SAFETY_CAR_ENDING
        return CalloutVariant.VIRTUAL_SAFETY_CAR if vsc else EventType.SAFETY_CAR
    return event.type


def callout_event(clip: str, *, created_at: float) -> EventRecord:
    """A synthetic event that plays ``clip`` (a voice test)."""
    event_type, payload = CALLOUT_CLIPS[clip]
    return EventRecord(id=None, session_id=0, type=event_type, priority=1, lap=None,
                       created_at=float(created_at), payload=dict(payload))


def callout_clips(event_types: Collection[str]) -> list[str]:
    """The clips that announce the given event types (a policy's fixed-callout types)."""
    return sorted(c for c, (t, _) in CALLOUT_CLIPS.items() if t in event_types)


# One WAV per clip.
STANDARD_CALLOUT_FILES: tuple[str, ...] = tuple(f"{c}.wav" for c in sorted(CALLOUT_CLIPS))


def load_wav_frame(path: Path | str) -> AudioFrame:
    """Load a PCM16 WAV file into a mono AudioFrame (downmixing stereo if needed)."""
    wav_path = Path(path)
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if sampwidth != 2:
        raise ValueError(f"Expected 16-bit PCM WAV for '{wav_path}', got {sampwidth * 8}-bit")
    if channels == 2 and raw:
        samples = np.frombuffer(raw, dtype="<i2").reshape(-1, 2)
        mono = np.rint(samples.mean(axis=1)).astype("<i2").tobytes()
        channels = 1
        raw = mono
    elif channels not in (1, 2):
        raise ValueError(f"Unsupported channel count {channels} in '{wav_path}'")

    return AudioFrame(
        pcm_bytes=raw,
        sample_rate_hz=int(rate),
        channels=int(channels),
        sample_width_bytes=2,
    )


def synthesize_alert_tone(*, sample_rate_hz: int = 16000) -> AudioFrame:
    """Synthesize a crisp short double-beep radio alert tone for critical events during PTT."""
    beep1_n = max(1, int(round(0.045 * sample_rate_hz)))
    gap_n = max(1, int(round(0.020 * sample_rate_hz)))
    beep2_n = max(1, int(round(0.055 * sample_rate_hz)))

    t1 = np.arange(beep1_n, dtype=np.float32) / float(sample_rate_hz)
    t2 = np.arange(beep2_n, dtype=np.float32) / float(sample_rate_hz)
    part1 = np.sin(2.0 * np.pi * 1200.0 * t1) * 9000.0
    gap = np.zeros(gap_n, dtype=np.float32)
    part2 = np.sin(2.0 * np.pi * 1550.0 * t2) * 9500.0
    pcm = np.concatenate((part1, gap, part2)).astype("<i2").tobytes()
    return AudioFrame(pcm_bytes=pcm, sample_rate_hz=sample_rate_hz, channels=1)


def synthesize_callout_fallback(
    event_type: str,
    *,
    sample_rate_hz: int = 16000,
    duration_ms: int = 140,
) -> AudioFrame:
    """Generate a deterministic PCM callout tone keyed by event_type when no WAV exists."""
    digest = hashlib.sha256(event_type.encode("utf-8")).digest()
    base_freq = 440.0 + (digest[0] % 8) * 55.0
    n_samples = max(1, int(round(ms_to_s(duration_ms) * sample_rate_hz)))
    t = np.arange(n_samples, dtype=np.float32) / float(sample_rate_hz)
    envelope = np.linspace(1.0, 0.25, num=n_samples, dtype=np.float32)
    pcm = (np.sin(2.0 * np.pi * base_freq * t) * 7000.0 * envelope).astype("<i2").tobytes()
    return AudioFrame(pcm_bytes=pcm, sample_rate_hz=sample_rate_hz, channels=1)


class CalloutLibrary:
    """Loads pre-recorded WAV callout clips from disk with deterministic PCM fallbacks."""

    def __init__(
        self,
        callouts_dir: Path | str | None = Path("assets/callouts"),
        *,
        clips: Mapping[str, AudioFrame] | None = None,
        alert_tone: AudioFrame | None = None,
        sample_rate_hz: int = 16000,
    ) -> None:
        self.callouts_dir = Path(callouts_dir) if callouts_dir is not None else None
        self.sample_rate_hz = int(sample_rate_hz)
        self._overrides: dict[str, AudioFrame] = dict(clips or {})
        self._alert_override = alert_tone
        self._cache: dict[str, AudioFrame] = {}
        self._alert_cache: AudioFrame | None = None

    def get_alert_tone(self) -> AudioFrame:
        """Return the alert tone played immediately for critical events while PTT is held."""
        if self._alert_override is not None:
            return self._alert_override
        if self._alert_cache is not None:
            return self._alert_cache
        if self.callouts_dir is not None:
            wav_path = self.callouts_dir / "alert_tone.wav"
            if wav_path.exists():
                self._alert_cache = load_wav_frame(wav_path)
                logger.debug(
                    "Loaded alert tone WAV '%s' (%d bytes, %dHz)",
                    wav_path,
                    len(self._alert_cache.pcm_bytes),
                    self._alert_cache.sample_rate_hz,
                )
                return self._alert_cache
        self._alert_cache = synthesize_alert_tone(sample_rate_hz=self.sample_rate_hz)
        logger.debug("Synthesized fallback alert tone (%d bytes)", len(self._alert_cache.pcm_bytes))
        return self._alert_cache

    def clip_for_event(self, event: EventRecord) -> AudioFrame:
        """Return the clip for an event, using its variant clip (e.g. race start) when present."""
        key = clip_key(event)
        base = VARIANT_CLIP_FALLBACKS.get(key)
        if base is None:
            return self.get_clip(key)
        if key in self._overrides or key in self._cache:
            return self.get_clip(key)
        if self.callouts_dir is not None and (self.callouts_dir / f"{key}.wav").exists():
            return self.get_clip(key)
        return self.get_clip(base)

    def get_clip(self, event_type: str) -> AudioFrame:
        """Return the WAV clip for event_type, falling back to deterministic chime PCM."""
        if event_type in self._overrides:
            return self._overrides[event_type]
        if event_type in self._cache:
            return self._cache[event_type]
        if self.callouts_dir is not None:
            wav_path = self.callouts_dir / f"{event_type}.wav"
            if wav_path.exists():
                frame = load_wav_frame(wav_path)
                self._cache[event_type] = frame
                logger.debug(
                    "Loaded callout WAV '%s' (%d bytes, %dHz)",
                    wav_path,
                    len(frame.pcm_bytes),
                    frame.sample_rate_hz,
                )
                return frame
        frame = synthesize_callout_fallback(event_type, sample_rate_hz=self.sample_rate_hz)
        self._cache[event_type] = frame
        logger.debug(
            "Using synthesized fallback chime for callout '%s' (WAV not found in %s)",
            event_type,
            self.callouts_dir,
        )
        return frame

    def describe_event(self, event: EventRecord) -> str:
        """Return a short radio phrase describing a fixed callout event."""
        if event.type == EventType.YELLOW_FLAG and "sector" in event.payload:
            return f"Yellow flag sector {event.payload['sector']}."
        return DEFAULT_CALLOUT_PHRASES.get(clip_key(event), f"Event {event.type}.")

    def missing_wav_files(self) -> list[str]:
        """Return filenames from STANDARD_CALLOUT_FILES not yet present on disk."""
        if self.callouts_dir is None:
            return list(STANDARD_CALLOUT_FILES)
        return [
            name
            for name in STANDARD_CALLOUT_FILES
            if not (self.callouts_dir / name).exists()
        ]
