"""Audio input capture (Win32 waveIn), local pre-roll ring buffer, and PCM helpers."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
import wave
from abc import ABC, abstractmethod
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from racing.common.units import MS_PER_S, ms_to_s

if TYPE_CHECKING:
    from racing.app.agent.audio.player import AudioFrame, AudioOutputStream, AudioPlayer
    from racing.common.config import AudioConfig

logger = logging.getLogger("racing.app.agent.audio")


@dataclass(frozen=True)
class AudioFormat:
    """Mono/stereo linear PCM format descriptor."""

    sample_rate_hz: int = 16000
    channels: int = 1
    sample_width_bytes: int = 2

    @property
    def frame_bytes(self) -> int:
        return self.channels * self.sample_width_bytes

    @property
    def bytes_per_second(self) -> int:
        return self.sample_rate_hz * self.frame_bytes

    def ms_to_bytes(self, duration_ms: float) -> int:
        """Whole frames of PCM lasting ``duration_ms``."""
        if duration_ms <= 0:
            return 0
        raw = int(round(ms_to_s(duration_ms) * self.bytes_per_second))
        fb = self.frame_bytes
        return raw - (raw % fb)

    def bytes_to_ms(self, n_bytes: int) -> float:
        """How long ``n_bytes`` of PCM play for (0 for a format without samples)."""
        bps = self.bytes_per_second
        return n_bytes / bps * MS_PER_S if bps > 0 else 0.0


@dataclass(frozen=True)
class AudioDeviceInfo:
    """Metadata for an available audio capture device."""

    index: int
    name: str
    channels: int


class PreRollRingBuffer:
    """Strictly in-memory rolling buffer keeping only the latest pre_roll_ms of PCM audio."""

    def __init__(self, fmt: AudioFormat, pre_roll_ms: int) -> None:
        self.fmt = fmt
        self.pre_roll_ms = max(0, int(pre_roll_ms))
        self.max_bytes = fmt.ms_to_bytes(self.pre_roll_ms)
        self._buf = bytearray()

    @property
    def buffered_bytes(self) -> int:
        return len(self._buf)

    @property
    def buffered_ms(self) -> float:
        return round(self.fmt.bytes_to_ms(len(self._buf)), 2)

    def push(self, pcm_bytes: bytes) -> None:
        """Append audio and discard oldest bytes beyond max_bytes."""
        if not pcm_bytes or self.max_bytes <= 0:
            return
        if len(pcm_bytes) >= self.max_bytes:
            tail = pcm_bytes[-self.max_bytes :]
            rem = len(tail) % self.fmt.frame_bytes
            if rem:
                tail = tail[rem:]
            self._buf = bytearray(tail)
            return
        self._buf.extend(pcm_bytes)
        overflow = len(self._buf) - self.max_bytes
        if overflow > 0:
            rem = overflow % self.fmt.frame_bytes
            if rem:
                overflow += self.fmt.frame_bytes - rem
            del self._buf[:overflow]

    def snapshot_and_clear(self) -> bytes:
        """Return buffered pre-roll audio and empty the ring buffer."""
        if not self._buf:
            return b""
        data = bytes(self._buf)
        self._buf.clear()
        return data

    def clear(self) -> None:
        """Discard all buffered pre-roll audio."""
        self._buf.clear()


def resample_pcm16_mono(pcm: bytes, src_rate_hz: int, dst_rate_hz: int) -> bytes:
    """Resample 16-bit signed LE mono PCM between sample rates using linear interpolation."""
    if not pcm or src_rate_hz == dst_rate_hz:
        return pcm
    if src_rate_hz <= 0 or dst_rate_hz <= 0:
        raise ValueError("Sample rates must be positive")
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    if samples.size == 0:
        return b""
    dst_len = max(1, int(round(samples.size * (dst_rate_hz / src_rate_hz))))
    src_x = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
    dst_x = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
    resampled = np.interp(dst_x, src_x, samples)
    clipped = np.clip(np.rint(resampled), -32768, 32767).astype("<i2")
    return clipped.tobytes()


def save_wav(
    path: Path | str,
    pcm_bytes: bytes,
    fmt: AudioFormat = AudioFormat(),
) -> Path:
    """Write raw PCM frames to a standard RIFF WAV file."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out), "wb") as wf:
        wf.setnchannels(fmt.channels)
        wf.setsampwidth(fmt.sample_width_bytes)
        wf.setframerate(fmt.sample_rate_hz)
        wf.writeframes(pcm_bytes)
    return out


class AudioInputStream(ABC):
    """Non-blocking PCM audio capture stream abstraction."""

    fmt: AudioFormat

    @abstractmethod
    def start(self) -> None:
        """Open and begin capturing PCM frames."""

    @abstractmethod
    def read_available(self) -> bytes:
        """Drain and return all newly captured PCM bytes without blocking."""

    @abstractmethod
    def stop(self) -> None:
        """Stop capture and release underlying device resources."""


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class _WAVEINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
    ]


class WAVEHDR(ctypes.Structure):
    pass


WAVEHDR._fields_ = [
    ("lpData", ctypes.c_void_p),
    ("dwBufferLength", wintypes.DWORD),
    ("dwBytesRecorded", wintypes.DWORD),
    ("dwUser", ctypes.c_size_t),
    ("dwFlags", wintypes.DWORD),
    ("dwLoops", wintypes.DWORD),
    ("lpNext", ctypes.c_void_p),
    ("reserved", ctypes.c_size_t),
]

WAVE_FORMAT_PCM = 1
WAVE_MAPPER = 0xFFFFFFFF
MMSYSERR_NOERROR = 0
WHDR_DONE = 0x00000001


def _load_winmm_wavein():
    if sys.platform != "win32":
        raise RuntimeError("Win32 waveIn API is supported on Windows only")
    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    winmm.waveInGetNumDevs.argtypes = []
    winmm.waveInGetNumDevs.restype = wintypes.UINT
    winmm.waveInGetDevCapsW.argtypes = [
        ctypes.c_size_t,
        ctypes.POINTER(_WAVEINCAPSW),
        wintypes.UINT,
    ]
    winmm.waveInGetDevCapsW.restype = wintypes.UINT
    winmm.waveInOpen.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.UINT,
        ctypes.POINTER(WAVEFORMATEX),
        ctypes.c_size_t,
        ctypes.c_size_t,
        wintypes.DWORD,
    ]
    winmm.waveInOpen.restype = wintypes.UINT
    winmm.waveInPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wintypes.UINT]
    winmm.waveInPrepareHeader.restype = wintypes.UINT
    winmm.waveInUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wintypes.UINT]
    winmm.waveInUnprepareHeader.restype = wintypes.UINT
    winmm.waveInAddBuffer.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wintypes.UINT]
    winmm.waveInAddBuffer.restype = wintypes.UINT
    winmm.waveInStart.argtypes = [ctypes.c_void_p]
    winmm.waveInStart.restype = wintypes.UINT
    winmm.waveInStop.argtypes = [ctypes.c_void_p]
    winmm.waveInStop.restype = wintypes.UINT
    winmm.waveInReset.argtypes = [ctypes.c_void_p]
    winmm.waveInReset.restype = wintypes.UINT
    winmm.waveInClose.argtypes = [ctypes.c_void_p]
    winmm.waveInClose.restype = wintypes.UINT
    return winmm


def list_input_devices() -> list[AudioDeviceInfo]:
    """List Windows waveIn microphone / line-in capture devices."""
    if sys.platform != "win32":
        return []
    winmm = _load_winmm_wavein()
    count = int(winmm.waveInGetNumDevs())
    caps = _WAVEINCAPSW()
    caps_size = ctypes.sizeof(_WAVEINCAPSW)
    devices: list[AudioDeviceInfo] = []
    for idx in range(count):
        if int(winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), caps_size)) == MMSYSERR_NOERROR:
            devices.append(
                AudioDeviceInfo(
                    index=idx,
                    name=str(caps.szPname).strip() or f"Input {idx}",
                    channels=int(caps.wChannels),
                )
            )
    return devices


class Win32WaveInStream(AudioInputStream):
    """Low-overhead Win32 waveIn PCM capture stream with no external audio dependencies."""

    def __init__(
        self,
        fmt: AudioFormat = AudioFormat(),
        *,
        device: str = "default",
        chunk_ms: int = 20,
        num_buffers: int = 8,
    ) -> None:
        self.fmt = fmt
        self.device = device
        self.chunk_ms = max(10, int(chunk_ms))
        self.num_buffers = max(4, int(num_buffers))
        self._winmm = _load_winmm_wavein()
        self._handle: ctypes.c_void_p | None = None
        self._buffers: list[tuple[WAVEHDR, ctypes.Array[ctypes.c_char]]] = []
        self._queue: deque[bytes] = deque()
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def _resolve_device_id(self) -> int:
        if not self.device or self.device.strip().lower() == "default":
            return WAVE_MAPPER
        needle = self.device.strip().lower()
        for dev in list_input_devices():
            if needle in dev.name.lower():
                return dev.index
        raise ValueError(f"Audio input device matching '{self.device}' not found")

    def start(self) -> None:
        if self._handle is not None:
            return
        dev_id = self._resolve_device_id()
        wfx = WAVEFORMATEX(
            wFormatTag=WAVE_FORMAT_PCM,
            nChannels=self.fmt.channels,
            nSamplesPerSec=self.fmt.sample_rate_hz,
            nAvgBytesPerSec=self.fmt.bytes_per_second,
            nBlockAlign=self.fmt.frame_bytes,
            wBitsPerSample=self.fmt.sample_width_bytes * 8,
            cbSize=0,
        )
        handle = ctypes.c_void_p()
        rc = int(
            self._winmm.waveInOpen(
                ctypes.byref(handle),
                dev_id,
                ctypes.byref(wfx),
                0,
                0,
                0,
            )
        )
        if rc != MMSYSERR_NOERROR:
            raise OSError(f"waveInOpen failed with MMSYSERR code {rc}")

        self._handle = handle
        buf_bytes = max(self.fmt.frame_bytes, self.fmt.ms_to_bytes(self.chunk_ms))
        hdr_size = ctypes.sizeof(WAVEHDR)
        try:
            for _ in range(self.num_buffers):
                raw_buf = ctypes.create_string_buffer(buf_bytes)
                hdr = WAVEHDR(
                    lpData=ctypes.addressof(raw_buf),
                    dwBufferLength=buf_bytes,
                )
                if int(self._winmm.waveInPrepareHeader(handle, ctypes.byref(hdr), hdr_size)) != MMSYSERR_NOERROR:
                    raise OSError("waveInPrepareHeader failed")
                if int(self._winmm.waveInAddBuffer(handle, ctypes.byref(hdr), hdr_size)) != MMSYSERR_NOERROR:
                    raise OSError("waveInAddBuffer failed")
                self._buffers.append((hdr, raw_buf))

            if int(self._winmm.waveInStart(handle)) != MMSYSERR_NOERROR:
                raise OSError("waveInStart failed")
        except Exception:
            self.stop()
            raise

        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._pump_loop, name="ptt-wavein", daemon=True)
        self._thread.start()
        logger.info(
            "Audio capture stream opened (device=%s, rate=%dHz, channels=%d)",
            self.device,
            self.fmt.sample_rate_hz,
            self.fmt.channels,
        )

    def _pump_loop(self) -> None:
        hdr_size = ctypes.sizeof(WAVEHDR)
        while not self._stop_evt.is_set() and self._handle is not None:
            any_done = False
            for hdr, raw_buf in self._buffers:
                if hdr.dwFlags & WHDR_DONE:
                    any_done = True
                    nbytes = int(hdr.dwBytesRecorded)
                    if nbytes > 0:
                        chunk = bytes(raw_buf[:nbytes])
                        with self._lock:
                            self._queue.append(chunk)
                    hdr.dwFlags &= ~WHDR_DONE
                    hdr.dwBytesRecorded = 0
                    self._winmm.waveInAddBuffer(self._handle, ctypes.byref(hdr), hdr_size)
            if not any_done:
                time.sleep(0.005)

    def read_available(self) -> bytes:
        with self._lock:
            if not self._queue:
                return b""
            chunks = list(self._queue)
            self._queue.clear()
        return b"".join(chunks)

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._handle is not None:
            hdr_size = ctypes.sizeof(WAVEHDR)
            self._winmm.waveInStop(self._handle)
            self._winmm.waveInReset(self._handle)
            for hdr, _ in self._buffers:
                self._winmm.waveInUnprepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
            self._winmm.waveInClose(self._handle)
            self._handle = None
            logger.debug("Audio capture stream closed (device=%s)", self.device)
        self._buffers.clear()
        with self._lock:
            self._queue.clear()


class AudioIO:
    """Single audio owner combining mic capture, output playback, flush, and resampling."""

    def __init__(
        self,
        config: AudioConfig | None = None,
        *,
        input_stream: AudioInputStream | None = None,
        output_stream: AudioOutputStream | None = None,
        player: AudioPlayer | None = None,
    ) -> None:
        sample_rate_hz = config.sample_rate_hz if config is not None else 16000
        channels = config.channels if config is not None else 1
        default_fmt = AudioFormat(sample_rate_hz=sample_rate_hz, channels=channels)

        self._input_device = config.input_device if config is not None else "default"
        self._output_device = config.output_device if config is not None else "default"
        self._input_stream = input_stream
        self._input_format = input_stream.fmt if input_stream is not None else default_fmt

        if player is not None:
            self._player: AudioPlayer | None = player
            self._output_stream: AudioOutputStream | None = output_stream
            self._output_format = player.fmt
        elif output_stream is not None:
            from racing.app.agent.audio.player import AudioPlayer

            self._output_stream = output_stream
            self._player = AudioPlayer(output_stream)
            self._output_format = output_stream.fmt
        else:
            self._output_stream = None
            self._player = None
            self._output_format = default_fmt

    @property
    def input_format(self) -> AudioFormat:
        """Return capture PCM format."""
        return self._input_format

    @property
    def output_format(self) -> AudioFormat:
        """Return playback PCM format."""
        return self._output_format

    @property
    def input_stream(self) -> AudioInputStream:
        """Return capture stream, creating Win32WaveInStream on demand."""
        if self._input_stream is None:
            self._input_stream = Win32WaveInStream(
                self._input_format,
                device=self._input_device,
            )
        return self._input_stream

    @property
    def player(self) -> AudioPlayer:
        """Return AudioPlayer, creating it with Win32WaveOutStream on demand."""
        if self._player is None:
            from racing.app.agent.audio.player import AudioPlayer

            self._player = AudioPlayer(
                self._output_stream,
                fmt=self._output_format,
                device=self._output_device,
            )
        return self._player

    def start(self) -> None:
        """Start capture and playback streams."""
        logger.debug(
            "Starting AudioIO (in=%s %dHz, out=%s %dHz)",
            self._input_device,
            self._input_format.sample_rate_hz,
            self._output_device,
            self._output_format.sample_rate_hz,
        )
        self.input_stream.start()
        self.player.start()

    def capture(self) -> bytes:
        """Drain newly captured PCM bytes without blocking."""
        return self.input_stream.read_available()

    def play(self, frame: AudioFrame) -> None:
        """Play an AudioFrame (resampling if its sample rate differs)."""
        self.player.play(frame)

    def play_clip(self, clip: bytes | AudioFrame, *, sample_rate_hz: int | None = None) -> None:
        """Play a fixed callout clip or alert tone."""
        self.player.play_clip(clip, sample_rate_hz=sample_rate_hz)

    def flush_output(self) -> None:
        """Immediately flush active output playback for barge-in cancellation."""
        logger.debug("Flushing audio output buffer")
        if self._player is not None:
            self._player.flush()
        elif self._output_stream is not None:
            self._output_stream.flush()

    def stop(self) -> None:
        """Stop both input and output audio streams cleanly."""
        logger.debug("Stopping AudioIO")
        if self._input_stream is not None:
            self._input_stream.stop()
        if self._player is not None:
            self._player.stop()
        elif self._output_stream is not None:
            self._output_stream.stop()

    @property
    def is_playing(self) -> bool:
        """Return True while audio output is actively playing."""
        return self._player.is_playing if self._player is not None else False

    @staticmethod
    def resample(pcm: bytes, src_rate_hz: int, dst_rate_hz: int) -> bytes:
        """Resample 16-bit mono PCM between sample rates."""
        return resample_pcm16_mono(pcm, src_rate_hz, dst_rate_hz)

    def __enter__(self) -> AudioIO:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()
