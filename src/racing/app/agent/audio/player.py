"""Audio output playback (Win32 waveOut), AudioFrame, and AudioPlayer abstraction."""

from __future__ import annotations

import ctypes
import sys
import threading
from abc import ABC, abstractmethod
from ctypes import wintypes
from dataclasses import dataclass

from racing.app.agent.audio.io import (
    _MMSYSERR_NOERROR,
    _WAVE_FORMAT_PCM,
    _WAVE_MAPPER,
    _WAVEFORMATEX,
    _WAVEHDR,
    _WHDR_DONE,
    AudioDeviceInfo,
    AudioFormat,
    resample_pcm16_mono,
)


@dataclass(frozen=True)
class AudioFrame:
    """Chunk of raw PCM audio frames with sample format metadata."""

    pcm_bytes: bytes
    sample_rate_hz: int = 16000
    channels: int = 1
    sample_width_bytes: int = 2

    @property
    def fmt(self) -> AudioFormat:
        """Return matching AudioFormat descriptor for this frame."""
        return AudioFormat(
            sample_rate_hz=self.sample_rate_hz,
            channels=self.channels,
            sample_width_bytes=self.sample_width_bytes,
        )

    @property
    def duration_ms(self) -> float:
        """Return playback duration of this frame in milliseconds."""
        bps = self.fmt.bytes_per_second
        if bps <= 0:
            return 0.0
        return (len(self.pcm_bytes) / bps) * 1000.0


class AudioOutputStream(ABC):
    """Non-blocking PCM audio playback stream abstraction."""

    fmt: AudioFormat

    @abstractmethod
    def start(self) -> None:
        """Open and prepare the underlying audio output device."""

    @abstractmethod
    def write(self, pcm_bytes: bytes) -> None:
        """Enqueue PCM frames for playback."""

    @abstractmethod
    def flush(self) -> None:
        """Immediately silence and discard any queued audio (barge-in)."""

    @abstractmethod
    def stop(self) -> None:
        """Flush playback and release underlying device resources."""

    @property
    @abstractmethod
    def is_playing(self) -> bool:
        """Return True while audio buffers are queued or playing."""


class _WAVEOUTCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("dwSupport", wintypes.DWORD),
    ]


def _load_winmm_waveout():
    if sys.platform != "win32":
        raise RuntimeError("Win32 waveOut API is supported on Windows only")
    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    winmm.waveOutGetNumDevs.argtypes = []
    winmm.waveOutGetNumDevs.restype = wintypes.UINT
    winmm.waveOutGetDevCapsW.argtypes = [
        ctypes.c_size_t,
        ctypes.POINTER(_WAVEOUTCAPSW),
        wintypes.UINT,
    ]
    winmm.waveOutGetDevCapsW.restype = wintypes.UINT
    winmm.waveOutOpen.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.UINT,
        ctypes.POINTER(_WAVEFORMATEX),
        ctypes.c_size_t,
        ctypes.c_size_t,
        wintypes.DWORD,
    ]
    winmm.waveOutOpen.restype = wintypes.UINT
    winmm.waveOutPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
    winmm.waveOutPrepareHeader.restype = wintypes.UINT
    winmm.waveOutWrite.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
    winmm.waveOutWrite.restype = wintypes.UINT
    winmm.waveOutUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
    winmm.waveOutUnprepareHeader.restype = wintypes.UINT
    winmm.waveOutReset.argtypes = [ctypes.c_void_p]
    winmm.waveOutReset.restype = wintypes.UINT
    winmm.waveOutClose.argtypes = [ctypes.c_void_p]
    winmm.waveOutClose.restype = wintypes.UINT
    return winmm


def list_output_devices() -> list[AudioDeviceInfo]:
    """List Windows waveOut speaker / headphone playback devices."""
    if sys.platform != "win32":
        return []
    winmm = _load_winmm_waveout()
    count = int(winmm.waveOutGetNumDevs())
    caps = _WAVEOUTCAPSW()
    caps_size = ctypes.sizeof(_WAVEOUTCAPSW)
    devices: list[AudioDeviceInfo] = []
    for idx in range(count):
        if int(winmm.waveOutGetDevCapsW(idx, ctypes.byref(caps), caps_size)) == _MMSYSERR_NOERROR:
            devices.append(
                AudioDeviceInfo(
                    index=idx,
                    name=str(caps.szPname).strip() or f"Output {idx}",
                    channels=int(caps.wChannels),
                )
            )
    return devices


class Win32WaveOutStream(AudioOutputStream):
    """Low-overhead Win32 waveOut PCM playback stream with instant waveOutReset flush."""

    def __init__(
        self,
        fmt: AudioFormat = AudioFormat(),
        *,
        device: str = "default",
    ) -> None:
        self.fmt = fmt
        self.device = device
        self._winmm = _load_winmm_waveout()
        self._handle: ctypes.c_void_p | None = None
        self._pending: list[tuple[_WAVEHDR, ctypes.Array[ctypes.c_char]]] = []
        self._lock = threading.Lock()

    def _resolve_device_id(self) -> int:
        if not self.device or self.device.strip().lower() == "default":
            return _WAVE_MAPPER
        needle = self.device.strip().lower()
        devices = list_output_devices()
        if needle.isdigit():
            wanted_idx = int(needle)
            for dev in devices:
                if dev.index == wanted_idx:
                    return dev.index
        for dev in devices:
            if needle in dev.name.lower():
                return dev.index
        raise ValueError(f"Audio output device matching '{self.device}' not found")

    def _reclaim_done_locked(self) -> None:
        if self._handle is None or not self._pending:
            return
        hdr_size = ctypes.sizeof(_WAVEHDR)
        remaining: list[tuple[_WAVEHDR, ctypes.Array[ctypes.c_char]]] = []
        for hdr, raw_buf in self._pending:
            if hdr.dwFlags & _WHDR_DONE:
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
            else:
                remaining.append((hdr, raw_buf))
        self._pending = remaining

    def start(self) -> None:
        with self._lock:
            if self._handle is not None:
                return
            dev_id = self._resolve_device_id()
            wfx = _WAVEFORMATEX(
                wFormatTag=_WAVE_FORMAT_PCM,
                nChannels=self.fmt.channels,
                nSamplesPerSec=self.fmt.sample_rate_hz,
                nAvgBytesPerSec=self.fmt.bytes_per_second,
                nBlockAlign=self.fmt.frame_bytes,
                wBitsPerSample=self.fmt.sample_width_bytes * 8,
                cbSize=0,
            )
            handle = ctypes.c_void_p()
            rc = int(
                self._winmm.waveOutOpen(
                    ctypes.byref(handle),
                    dev_id,
                    ctypes.byref(wfx),
                    0,
                    0,
                    0,
                )
            )
            if rc != _MMSYSERR_NOERROR:
                raise OSError(f"waveOutOpen failed with MMSYSERR code {rc}")
            self._handle = handle

    def write(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        self.start()
        hdr_size = ctypes.sizeof(_WAVEHDR)
        with self._lock:
            if self._handle is None:
                raise RuntimeError("Audio output stream is closed")
            self._reclaim_done_locked()
            raw_buf = ctypes.create_string_buffer(pcm_bytes, len(pcm_bytes))
            hdr = _WAVEHDR(
                lpData=ctypes.addressof(raw_buf),
                dwBufferLength=len(pcm_bytes),
            )
            if int(self._winmm.waveOutPrepareHeader(self._handle, ctypes.byref(hdr), hdr_size)) != _MMSYSERR_NOERROR:
                raise OSError("waveOutPrepareHeader failed")
            if int(self._winmm.waveOutWrite(self._handle, ctypes.byref(hdr), hdr_size)) != _MMSYSERR_NOERROR:
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
                raise OSError("waveOutWrite failed")
            self._pending.append((hdr, raw_buf))

    def flush(self) -> None:
        with self._lock:
            if self._handle is None:
                return
            self._winmm.waveOutReset(self._handle)
            hdr_size = ctypes.sizeof(_WAVEHDR)
            for hdr, _ in self._pending:
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
            self._pending.clear()

    def stop(self) -> None:
        with self._lock:
            if self._handle is None:
                return
            self._winmm.waveOutReset(self._handle)
            hdr_size = ctypes.sizeof(_WAVEHDR)
            for hdr, _ in self._pending:
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
            self._pending.clear()
            self._winmm.waveOutClose(self._handle)
            self._handle = None

    @property
    def is_playing(self) -> bool:
        with self._lock:
            self._reclaim_done_locked()
            return bool(self._pending)


class MemoryAudioOutputStream(AudioOutputStream):
    """Deterministic in-memory output stream for offline tests and headless runs."""

    def __init__(self, fmt: AudioFormat = AudioFormat()) -> None:
        self.fmt = fmt
        self.started = False
        self.stopped = False
        self.flush_count = 0
        self.written_chunks: list[bytes] = []
        self._playing = False

    def start(self) -> None:
        self.started = True
        self.stopped = False

    def write(self, pcm_bytes: bytes) -> None:
        if not self.started:
            self.start()
        if pcm_bytes:
            self.written_chunks.append(bytes(pcm_bytes))
            self._playing = True

    def flush(self) -> None:
        self.flush_count += 1
        self._playing = False

    def stop(self) -> None:
        self.flush()
        self.stopped = True

    @property
    def is_playing(self) -> bool:
        return self._playing

    def all_bytes(self) -> bytes:
        """Concatenate all written PCM chunks."""
        return b"".join(self.written_chunks)


class AudioPlayer:
    """Plays AudioFrames and raw clips through an AudioOutputStream, resampling on boundary."""

    def __init__(
        self,
        output_stream: AudioOutputStream | None = None,
        *,
        fmt: AudioFormat = AudioFormat(),
        device: str = "default",
    ) -> None:
        self._stream: AudioOutputStream | None = output_stream
        self._fmt = output_stream.fmt if output_stream is not None else fmt
        self._device = device

    @property
    def fmt(self) -> AudioFormat:
        """Return target playback format."""
        return self._fmt

    def _ensure_stream(self) -> AudioOutputStream:
        if self._stream is None:
            self._stream = Win32WaveOutStream(self._fmt, device=self._device)
        return self._stream

    def start(self) -> None:
        """Open the underlying output stream."""
        self._ensure_stream().start()

    def play(self, frame: AudioFrame) -> None:
        """Resample if needed and enqueue an AudioFrame for playback."""
        if not frame.pcm_bytes:
            return
        if frame.channels != self._fmt.channels:
            raise ValueError(
                f"AudioFrame channels ({frame.channels}) does not match player channels ({self._fmt.channels})"
            )
        pcm = frame.pcm_bytes
        if frame.sample_rate_hz != self._fmt.sample_rate_hz:
            if frame.channels != 1 or frame.sample_width_bytes != 2:
                raise ValueError("Sample rate conversion only supports 16-bit mono PCM frames")
            pcm = resample_pcm16_mono(pcm, frame.sample_rate_hz, self._fmt.sample_rate_hz)
        self._ensure_stream().write(pcm)

    def play_clip(self, clip: bytes | AudioFrame, *, sample_rate_hz: int | None = None) -> None:
        """Convenience helper for fixed callouts and alert tones."""
        if isinstance(clip, AudioFrame):
            self.play(clip)
            return
        self.play(
            AudioFrame(
                pcm_bytes=clip,
                sample_rate_hz=sample_rate_hz or self._fmt.sample_rate_hz,
                channels=self._fmt.channels,
                sample_width_bytes=self._fmt.sample_width_bytes,
            )
        )

    def flush(self) -> None:
        """Immediately silence active playback."""
        if self._stream is not None:
            self._stream.flush()

    def stop(self) -> None:
        """Flush playback and release audio output resources."""
        if self._stream is not None:
            self._stream.stop()

    @property
    def is_playing(self) -> bool:
        """Return True while audio frames are actively playing."""
        return self._stream.is_playing if self._stream is not None else False

    def __enter__(self) -> AudioPlayer:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()
