"""Push-to-talk trigger state machine, pre-roll/tail-pad clip capture, and bind helper."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import numpy as np

from racing.app.agent.audio.io import (
    AudioFormat,
    AudioInputStream,
    PreRollRingBuffer,
    Win32WaveInStream,
)
from racing.app.agent.audio.keyboard import (
    KeyboardBackend,
    KeyboardTrigger,
    Win32KeyboardBackend,
    vk_to_key_name,
)
from racing.app.agent.audio.wheel import (
    WheelBackend,
    WheelTrigger,
    Win32WheelBackend,
)
from racing.common import config as _config
from racing.common.config import PushToTalkConfig, update_ptt_config

_VALID_BIND_TARGETS = frozenset({"keyboard", "wheel", "any"})
logger = logging.getLogger("racing.app.agent.ptt")


def _pcm_dbfs(pcm_bytes: bytes) -> float:
    """Compute RMS level in dBFS for 16-bit signed PCM audio."""
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return -120.0
    samples = np.frombuffer(pcm_bytes[:usable], dtype="<i2").astype(np.float32)
    rms = float(np.sqrt(np.mean(samples * samples))) / 32768.0
    if rms <= 1e-6:
        return -120.0
    return 20.0 * math.log10(rms)


def _measure_active_speech(
    pcm_bytes: bytes,
    fmt: AudioFormat,
    threshold_dbfs: float,
    *,
    frame_ms: int = 20,
) -> tuple[float, float]:
    """Return (active_ms_above_threshold, peak_frame_dbfs) across fixed-size frames."""
    frame_bytes = max(fmt.frame_bytes, fmt.ms_to_bytes(frame_ms))
    usable = len(pcm_bytes) - (len(pcm_bytes) % fmt.frame_bytes)
    if usable <= 0 or fmt.bytes_per_second <= 0:
        return 0.0, -120.0

    active_bytes = 0
    peak_dbfs = -120.0
    for offset in range(0, usable, frame_bytes):
        piece = pcm_bytes[offset : min(usable, offset + frame_bytes)]
        dbfs = _pcm_dbfs(piece)
        if dbfs > peak_dbfs:
            peak_dbfs = dbfs
        if dbfs >= threshold_dbfs:
            active_bytes += len(piece)
    active_ms = (active_bytes / fmt.bytes_per_second) * 1000.0
    return active_ms, peak_dbfs


@dataclass(frozen=True)
class BindResult:
    """Result returned after capturing a key or wheel button and updating config."""

    kind: str  # "keyboard" | "wheel"
    key_binding: str | None = None
    wheel_device: str | None = None
    wheel_device_name: str | None = None
    wheel_button: int | None = None
    config_path: Path | None = None


@dataclass(frozen=True)
class CapturedClip:
    """Bounded mono PCM clip captured between press and release (+ pre-roll & tail pad)."""

    pcm_bytes: bytes
    sample_rate_hz: int
    channels: int
    duration_ms: float
    held_ms: float
    pre_roll_ms: float
    tail_pad_ms: float
    trigger_source: str


def capture_next_input(
    *,
    target: str = "keyboard",
    keyboard_backend: KeyboardBackend | None = None,
    wheel_backend: WheelBackend | None = None,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.01,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> BindResult:
    """Wait for the next freshly pressed keyboard key or racing wheel button."""
    target_norm = target.strip().lower()
    if target_norm not in _VALID_BIND_TARGETS:
        raise ValueError(
            f"Invalid bind target '{target}'; expected one of {sorted(_VALID_BIND_TARGETS)}"
        )

    use_kb = target_norm in {"keyboard", "any"}
    use_wheel = target_norm in {"wheel", "any"}

    kb = keyboard_backend if (not use_kb or keyboard_backend is not None) else Win32KeyboardBackend()
    wb = wheel_backend if (not use_wheel or wheel_backend is not None) else Win32WheelBackend()

    baseline_keys: set[int] = set(kb.pressed_vks()) if (use_kb and kb is not None) else set()
    devices = wb.list_devices() if (use_wheel and wb is not None) else []
    baseline_wheel: dict[int, set[int]] = (
        {dev.device_index: set(wb.pressed_buttons(dev.device_index)) for dev in devices}
        if (use_wheel and wb is not None)
        else {}
    )

    start_ts = clock()
    last_dev_scan = start_ts
    while True:
        now = clock()
        if use_kb and kb is not None:
            curr_keys = set(kb.pressed_vks())
            baseline_keys &= curr_keys
            new_keys = sorted(curr_keys - baseline_keys)
            for vk in new_keys:
                key_name = vk_to_key_name(vk)
                if key_name is not None:
                    return BindResult(kind="keyboard", key_binding=key_name)

        if use_wheel and wb is not None:
            if (now - last_dev_scan) >= 0.25:
                devices = wb.list_devices()
                last_dev_scan = now
            for dev in devices:
                curr_btns = set(wb.pressed_buttons(dev.device_index))
                prev_held = baseline_wheel.setdefault(dev.device_index, set())
                prev_held &= curr_btns
                new_btns = sorted(curr_btns - prev_held)
                if new_btns:
                    return BindResult(
                        kind="wheel",
                        wheel_device=dev.guid,
                        wheel_device_name=dev.name,
                        wheel_button=int(new_btns[0]),
                    )

        if (now - start_ts) >= timeout_s:
            raise TimeoutError(
                f"No {target_norm} input pressed within {timeout_s:.1f}s"
            )
        sleep_fn(poll_interval_s)


def bind_push_to_talk_key(
    config_path: Path | str | None = None,
    *,
    target: str = "keyboard",
    source: str | None = None,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.01,
    keyboard_backend: KeyboardBackend | None = None,
    wheel_backend: WheelBackend | None = None,
    on_prompt: Callable[[str], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> BindResult:
    """Prompt the user to press a key/button, capture it, and update the config file."""
    target_norm = target.strip().lower()
    if target_norm not in _VALID_BIND_TARGETS:
        raise ValueError(
            f"Invalid bind target '{target}'; expected one of {sorted(_VALID_BIND_TARGETS)}"
        )

    prompt_fn = on_prompt if on_prompt is not None else print
    if target_norm == "keyboard":
        prompt_fn(
            f"Press the keyboard key to bind for Push-to-Talk (timeout {timeout_s:.0f}s)..."
        )
    elif target_norm == "wheel":
        prompt_fn(
            f"Press the racing wheel button to bind for Push-to-Talk (timeout {timeout_s:.0f}s)..."
        )
    else:
        prompt_fn(
            f"Press any keyboard key or racing wheel button for Push-to-Talk (timeout {timeout_s:.0f}s)..."
        )

    captured = capture_next_input(
        target=target_norm,
        keyboard_backend=keyboard_backend,
        wheel_backend=wheel_backend,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        clock=clock,
        sleep_fn=sleep_fn,
    )

    target_config = _config.CONFIG_PATH if config_path is None else config_path
    if captured.kind == "keyboard":
        written_path = update_ptt_config(
            target_config,
            key_binding=captured.key_binding,
            source=source,
        )
    else:
        written_path = update_ptt_config(
            target_config,
            wheel_device=captured.wheel_device,
            wheel_button=captured.wheel_button,
            source=source,
        )

    return BindResult(
        kind=captured.kind,
        key_binding=captured.key_binding,
        wheel_device=captured.wheel_device,
        wheel_device_name=captured.wheel_device_name,
        wheel_button=captured.wheel_button,
        config_path=written_path,
    )


class _PttState(StrEnum):
    IDLE = "idle"
    RECORDING = "recording"
    TAIL_PADDING = "tail_padding"
    WAIT_RELEASE = "wait_release"
    ALWAYS_ON = "always_on"


@dataclass(frozen=True)
class _PttListener:
    on_press: Callable[[str], None] | None = None
    on_release: Callable[[CapturedClip], None] | None = None
    on_audio: Callable[[bytes], None] | None = None


class PushToTalk:
    """Monitors keyboard/wheel PTT triggers (or always-on capture) and emits PCM audio."""

    def __init__(
        self,
        config: PushToTalkConfig,
        *,
        audio_stream: AudioInputStream | None = None,
        audio_format: AudioFormat | None = None,
        keyboard_backend: KeyboardBackend | None = None,
        wheel_backend: WheelBackend | None = None,
        on_press: Callable[[str], None] | None = None,
        on_release: Callable[[CapturedClip], None] | None = None,
        on_audio: Callable[[bytes], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        poll_interval_s: float = 0.01,
    ) -> None:
        self.config = config
        self._clock = clock
        self._poll_interval_s = float(poll_interval_s)
        self._listeners: list[_PttListener] = [_PttListener(on_press, on_release, on_audio)]

        if audio_stream is not None:
            self._audio_stream: AudioInputStream = audio_stream
            self.fmt = audio_stream.fmt
        else:
            self.fmt = audio_format or AudioFormat()
            self._audio_stream = Win32WaveInStream(self.fmt)

        self._use_kb = config.source in {"keyboard", "both"}
        self._use_wheel = config.source in {"wheel", "both"} and bool(config.wheel_device) and (
            config.wheel_button is not None
        )

        self._kb_trigger: KeyboardTrigger | None = None
        if self._use_kb:
            kb = keyboard_backend or Win32KeyboardBackend()
            self._kb_trigger = KeyboardTrigger(kb, config.key_binding)

        self._wheel_trigger: WheelTrigger | None = None
        if self._use_wheel:
            wb = wheel_backend or Win32WheelBackend()
            self._wheel_trigger = WheelTrigger(
                wb,
                config.wheel_device,
                config.wheel_button,
                clock=clock,
            )

        self._pre_roll = PreRollRingBuffer(self.fmt, config.pre_roll_ms)
        self._state = _PttState.ALWAYS_ON if self.is_always_on else _PttState.IDLE
        self._clip_buf = bytearray()
        self._press_ts: float = 0.0
        self._release_ts: float = 0.0
        self._held_ms: float = 0.0
        self._pre_roll_actual_ms: float = 0.0
        self._active_source: str = ""
        self._ambient_dbfs: float | None = None
        self._level_dbfs: float | None = None
        self._pre_roll_bytes_len: int = 0
        self._tail_pad_bytes_len: int = 0

        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def ambient_dbfs(self) -> float | None:
        """Estimated idle ambient microphone noise floor in dBFS."""
        return self._ambient_dbfs

    @property
    def level_dbfs(self) -> float | None:
        """The microphone's current level in dBFS, smoothed (None before any audio)."""
        return self._level_dbfs

    @property
    def is_always_on(self) -> bool:
        """Return True when running without PTT gating (continuous always-on capture)."""
        return self.config.source == "none"

    @property
    def pre_roll_buffer(self) -> PreRollRingBuffer:
        """Expose local pre-roll ring buffer for diagnostics/testing."""
        return self._pre_roll

    @property
    def is_recording(self) -> bool:
        return self._state in {_PttState.RECORDING, _PttState.TAIL_PADDING, _PttState.ALWAYS_ON}

    def _poll_trigger(self, now: float) -> tuple[bool, str]:
        if self._wheel_trigger is not None and self._wheel_trigger.is_pressed(now):
            return True, "wheel"
        if self._kb_trigger is not None and self._kb_trigger.is_pressed():
            return True, "keyboard"
        return False, ""

    def _finalize_clip(self, *, tail_pad_actual_ms: float) -> CapturedClip | None:
        raw_pcm = bytes(self._clip_buf)
        self._clip_buf.clear()
        if self._held_ms < self.config.min_clip_ms:
            logger.info(
                "PTT clip discarded (source=%s, held=%.0fms < min_clip_ms=%dms)",
                self._active_source,
                self._held_ms,
                self.config.min_clip_ms,
            )
            return None

        max_bytes = self.fmt.ms_to_bytes(self.config.max_clip_ms)
        if max_bytes > 0 and len(raw_pcm) > max_bytes:
            raw_pcm = raw_pcm[:max_bytes]

        if self.config.silence_gate_enabled and raw_pcm:
            frame_bytes = max(self.fmt.frame_bytes, self.fmt.ms_to_bytes(20))
            inner_len = len(raw_pcm) - self._pre_roll_bytes_len - self._tail_pad_bytes_len
            if self._tail_pad_bytes_len > 0 and inner_len >= frame_bytes:
                speech_pcm = raw_pcm[
                    self._pre_roll_bytes_len : len(raw_pcm) - self._tail_pad_bytes_len
                ]
            elif len(raw_pcm) - self._pre_roll_bytes_len >= frame_bytes:
                speech_pcm = raw_pcm[self._pre_roll_bytes_len :]
            else:
                speech_pcm = raw_pcm

            adaptive = (
                self._ambient_dbfs + self.config.min_snr_db
                if self._ambient_dbfs is not None
                else self.config.min_rms_dbfs
            )
            threshold_dbfs = min(
                max(self.config.min_rms_dbfs, adaptive),
                self.config.max_gate_dbfs,
            )
            active_ms, peak_dbfs = _measure_active_speech(speech_pcm, self.fmt, threshold_dbfs)
            if active_ms < self.config.min_speech_ms:
                logger.info(
                    "PTT clip discarded by silence gate (source=%s, held=%.0fms, peak=%.1fdBFS, "
                    "active=%.0fms < %dms, threshold=%.1fdBFS, ambient=%s)",
                    self._active_source,
                    self._held_ms,
                    peak_dbfs,
                    active_ms,
                    self.config.min_speech_ms,
                    threshold_dbfs,
                    f"{self._ambient_dbfs:.1f}dBFS" if self._ambient_dbfs is not None else "unset",
                )
                return None

        duration_ms = (
            round((len(raw_pcm) / self.fmt.bytes_per_second) * 1000.0, 2)
            if self.fmt.bytes_per_second > 0
            else 0.0
        )
        clip = CapturedClip(
            pcm_bytes=raw_pcm,
            sample_rate_hz=self.fmt.sample_rate_hz,
            channels=self.fmt.channels,
            duration_ms=duration_ms,
            held_ms=round(self._held_ms, 2),
            pre_roll_ms=round(self._pre_roll_actual_ms, 2),
            tail_pad_ms=round(tail_pad_actual_ms, 2),
            trigger_source=self._active_source,
        )
        logger.info(
            "PTT clip captured (source=%s, held=%.0fms, duration=%.0fms, bytes=%d)",
            clip.trigger_source,
            clip.held_ms,
            clip.duration_ms,
            len(clip.pcm_bytes),
        )
        self._emit_release(clip)
        return clip

    def step(
        self,
        now_s: float | None = None,
        pcm_chunk: bytes | None = None,
    ) -> CapturedClip | None:
        """Advance one PTT polling/capture step; returns CapturedClip when a clip completes."""
        now = self._clock() if now_s is None else float(now_s)
        chunk = self._audio_stream.read_available() if pcm_chunk is None else pcm_chunk
        self._update_level(chunk)
        if self.is_always_on:
            self._step_always_on(chunk)
            return None
        pressed, trig_src = self._poll_trigger(now)
        if self._state == _PttState.IDLE:
            return self._step_idle(now, chunk, pressed, trig_src)
        if self._state == _PttState.RECORDING:
            return self._step_recording(now, chunk, pressed)
        if self._state == _PttState.TAIL_PADDING:
            return self._step_tail_padding(now, chunk, pressed, trig_src)
        return self._step_wait_release(pressed)

    def _update_level(self, chunk: bytes) -> None:
        if chunk:
            dbfs = _pcm_dbfs(chunk)
            self._level_dbfs = dbfs if self._level_dbfs is None else 0.6 * self._level_dbfs + 0.4 * dbfs

    def _step_always_on(self, chunk: bytes) -> None:
        self._state = _PttState.ALWAYS_ON
        if chunk:
            self._emit_audio(chunk)

    def _step_idle(self, now: float, chunk: bytes, pressed: bool, trig_src: str) -> None:
        if pressed:
            self._begin_capture(now, chunk, trig_src)
        elif chunk:
            self._accumulate_pre_roll(chunk)

    def _begin_capture(self, now: float, chunk: bytes, trig_src: str) -> None:
        """Start a clip with the pre-roll in front of it, so the first syllable is kept."""
        pre_bytes = self._pre_roll.snapshot_and_clear()
        self._pre_roll_bytes_len = len(pre_bytes)
        self._tail_pad_bytes_len = 0
        self._pre_roll_actual_ms = (
            (len(pre_bytes) / self.fmt.bytes_per_second) * 1000.0
            if self.fmt.bytes_per_second > 0
            else 0.0
        )
        self._clip_buf = bytearray(pre_bytes)
        if chunk:
            self._clip_buf.extend(chunk)
        if self._clip_buf:
            self._emit_audio(bytes(self._clip_buf))
        self._press_ts = now
        self._active_source = trig_src
        self._state = _PttState.RECORDING
        logger.info("PTT pressed (source=%s, pre_roll=%.0fms)", trig_src, self._pre_roll_actual_ms)
        self._emit_press(trig_src)

    def _accumulate_pre_roll(self, chunk: bytes) -> None:
        """Keep the idle audio for the next pre-roll and track the ambient noise floor."""
        self._pre_roll.push(chunk)
        chunk_dbfs = _pcm_dbfs(chunk)
        self._ambient_dbfs = (
            chunk_dbfs if self._ambient_dbfs is None else (0.9 * self._ambient_dbfs + 0.1 * chunk_dbfs)
        )

    def _append_and_emit(self, chunk: bytes) -> None:
        if chunk:
            self._clip_buf.extend(chunk)
            self._emit_audio(chunk)

    def _step_recording(self, now: float, chunk: bytes, pressed: bool) -> CapturedClip | None:
        self._append_and_emit(chunk)
        held_ms = max(0.0, (now - self._press_ts) * 1000.0)
        if held_ms + 1e-6 >= self.config.max_clip_ms:
            return self._finalize_at_max_clip(pressed)
        if pressed:
            return None
        self._held_ms = held_ms
        self._release_ts = now
        if self.config.tail_pad_ms <= 0:
            self._state = _PttState.IDLE
            return self._finalize_clip(tail_pad_actual_ms=0.0)
        logger.debug("PTT released; entering tail padding (%dms)", self.config.tail_pad_ms)
        self._state = _PttState.TAIL_PADDING
        return None

    def _finalize_at_max_clip(self, pressed: bool) -> CapturedClip | None:
        logger.warning("PTT reached max_clip_ms (%dms); finalizing clip", self.config.max_clip_ms)
        self._held_ms = float(self.config.max_clip_ms)
        clip = self._finalize_clip(tail_pad_actual_ms=0.0)
        self._state = _PttState.WAIT_RELEASE if pressed else _PttState.IDLE
        return clip

    def _step_tail_padding(self, now: float, chunk: bytes, pressed: bool, trig_src: str) -> CapturedClip | None:
        self._append_and_emit(chunk)
        if pressed:
            self._resume_from_tail_pad(trig_src)
            return None
        if chunk:
            self._tail_pad_bytes_len += len(chunk)
        tail_elapsed_ms = max(0.0, (now - self._release_ts) * 1000.0)
        if tail_elapsed_ms + 1e-6 >= self.config.tail_pad_ms:
            self._state = _PttState.IDLE
            return self._finalize_clip(tail_pad_actual_ms=tail_elapsed_ms)
        return None

    def _resume_from_tail_pad(self, trig_src: str) -> None:
        """A re-press during the tail pad continues the same clip."""
        self._tail_pad_bytes_len = 0
        self._active_source = trig_src or self._active_source
        self._state = _PttState.RECORDING
        logger.info("PTT re-pressed during tail padding; continuing recording (source=%s)", self._active_source)
        self._emit_press(self._active_source)

    def _step_wait_release(self, pressed: bool) -> None:
        """After a clip hit max_clip_ms, wait for the button to be let go before listening again."""
        if not pressed:
            logger.debug("PTT input released after max_clip_ms; returning to IDLE")
            self._pre_roll.clear()
            self._state = _PttState.IDLE

    # ------------------------------------------------------------------ listeners

    def add_listener(
        self,
        *,
        on_press: Callable[[str], None] | None = None,
        on_release: Callable[[CapturedClip], None] | None = None,
        on_audio: Callable[[bytes], None] | None = None,
    ) -> Callable[[], None]:
        """Also notify these callbacks; returns a function that removes them again."""
        listener = _PttListener(on_press, on_release, on_audio)
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _emit_press(self, source: str) -> None:
        for listener in list(self._listeners):
            if listener.on_press is not None:
                listener.on_press(source)

    def _emit_release(self, clip: CapturedClip) -> None:
        for listener in list(self._listeners):
            if listener.on_release is not None:
                listener.on_release(clip)

    def _emit_audio(self, chunk: bytes) -> None:
        for listener in list(self._listeners):
            if listener.on_audio is not None:
                listener.on_audio(chunk)

    @property
    def is_running(self) -> bool:
        """True while the background capture thread runs."""
        return self._thread is not None

    def start(self) -> None:
        """Start the underlying audio stream and background PTT polling thread."""
        if self._thread is not None:
            return
        self._state = _PttState.ALWAYS_ON if self.is_always_on else _PttState.IDLE
        self._audio_stream.start()
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_loop, name="ptt-loop", daemon=True)
        self._thread.start()
        logger.info(
            "PushToTalk started (mode=%s, source=%s, key=%s, wheel_btn=%s)",
            "always-on" if self.is_always_on else "ptt",
            self.config.source,
            self.config.key_binding,
            self.config.wheel_button,
        )

    def _run_loop(self) -> None:
        while not self._stop_evt.is_set():
            self.step()
            time.sleep(self._poll_interval_s)

    def stop(self) -> None:
        """Stop polling, discard any uncommitted pre-roll audio, and close audio input."""
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._pre_roll.clear()
        self._clip_buf.clear()
        self._state = _PttState.IDLE
        self._audio_stream.stop()
        logger.debug("PushToTalk stopped")

    def __enter__(self) -> PushToTalk:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()
