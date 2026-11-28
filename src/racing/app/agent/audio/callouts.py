"""Fixed event callout clips, WAV loader, alert tones, and deterministic offline fallbacks."""

from __future__ import annotations

import hashlib
import logging
import wave
from pathlib import Path
from typing import Mapping

import numpy as np

from racing.app.agent.audio.player import AudioFrame
from racing.common.canonical import EventRecord
from racing.common.events.catalog import EventType

logger = logging.getLogger("racing.app.agent.callouts")

FIXED_CALLOUT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        EventType.RED_FLAG,
        EventType.YELLOW_FLAG,
        EventType.GREEN_FLAG,
        EventType.SAFETY_CAR,
        EventType.LOW_FUEL,
        EventType.CAR_DAMAGE,
        EventType.TELEMETRY_LOST,
        EventType.BLUE_FLAG,
        EventType.LAST_LAP,
        EventType.BLACK_FLAG,
        EventType.ORANGE_FLAG,
    }
)

DEFAULT_CALLOUT_PHRASES: dict[str, str] = {
    "red_flag": "Red flag, red flag. Session stopped.",
    "telemetry_lost": "Warning, telemetry stream lost.",
    "yellow_flag": "Yellow flag ahead, watch your speed.",
    "green_flag": "Green flag, track is clear.",
    "safety_car": "Safety car deployed.",
    "low_fuel": "Low fuel warning, manage fuel.",
    "car_damage": "Car damage detected.",
    "blue_flag": "Blue flag, let the car behind through.",
    "last_lap": "White flag, last lap. Bring it home.",
    "black_flag": "Black flag, black flag. Box this lap.",
    "orange_flag": "Meatball flag, mechanical problem. Box to repair.",
    "race_start": "Green flag, green flag. Race is on, go, go, go!",
}

# Optional clips for a variant of an event; when the WAV is missing the base event's clip plays.
VARIANT_CLIP_FALLBACKS: dict[str, str] = {
    "race_start": "green_flag",
}


def clip_key(event: EventRecord) -> str:
    """Clip name for an event: a variant such as ``race_start`` or the event type itself."""
    if event.type == EventType.GREEN_FLAG and event.payload.get("race_start"):
        return "race_start"
    return event.type


STANDARD_CALLOUT_FILES: tuple[str, ...] = (
    "red_flag.wav",
    "yellow_flag.wav",
    "green_flag.wav",
    "safety_car.wav",
    "low_fuel.wav",
    "car_damage.wav",
    "telemetry_lost.wav",
    "blue_flag.wav",
    "last_lap.wav",
    "black_flag.wav",
    "orange_flag.wav",
)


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
    n_samples = max(1, int(round((duration_ms / 1000.0) * sample_rate_hz)))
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
        if event.type == EventType.GREEN_FLAG and event.payload.get("race_start"):
            return DEFAULT_CALLOUT_PHRASES["race_start"]
        if event.type == EventType.GREEN_FLAG and event.payload.get("restart"):
            return "Green flag, race restarted."
        return DEFAULT_CALLOUT_PHRASES.get(event.type, f"Event {event.type}.")

    def missing_wav_files(self) -> list[str]:
        """Return filenames from STANDARD_CALLOUT_FILES not yet present on disk."""
        if self.callouts_dir is None:
            return list(STANDARD_CALLOUT_FILES)
        return [
            name
            for name in STANDARD_CALLOUT_FILES
            if not (self.callouts_dir / name).exists()
        ]
