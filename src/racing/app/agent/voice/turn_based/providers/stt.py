"""Concrete STT providers (Gemini, OpenAI, and optional faster_whisper)."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import site
from collections.abc import Callable
from typing import Any

import aiohttp
import numpy as np

from racing.app.agent.audio.io import resample_pcm16_mono
from racing.app.agent.voice.base import STT
from racing.app.agent.voice.turn_based.providers.http import (
    GEMINI,
    OPENAI,
    BaseAiohttpClient,
    SessionFactory,
    pcm16_to_wav_bytes,
)
from racing.common.config import DEFAULT_TURN_BASED_STT_MODELS, Provider

logger = logging.getLogger("racing.app.agent.voice.turn_based.stt")

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class OpenAISTT(BaseAiohttpClient, STT):
    """OpenAI Audio Transcriptions REST client via aiohttp."""

    vendor = OPENAI

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str | None = None,
        language: str | None = None,
        base_url: str | None = None,
        endpoint: str | None = None,
        session_factory: SessionFactory | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(session_factory=session_factory, timeout_s=timeout_s)
        self.api_key = api_key
        self.model = model or DEFAULT_TURN_BASED_STT_MODELS[Provider.OPENAI]
        self.language = language
        self.base_url = (base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        self.endpoint = endpoint

    def _url(self) -> str:
        return self.endpoint or f"{self.base_url}/audio/transcriptions"

    async def transcribe(self, audio: bytes, *, sample_rate_hz: int = 16000) -> str:
        if not audio:
            return ""
        self._require_credentials()
        wav_bytes = pcm16_to_wav_bytes(audio, sample_rate_hz=sample_rate_hz)
        form = aiohttp.FormData()
        form.add_field("file", wav_bytes, filename="driver.wav", content_type="audio/wav")
        form.add_field("model", self.model)
        if self.language:
            form.add_field("language", self.language)

        session = await self._get_session()
        async with session.post(self._url(), data=form, headers=self.vendor.auth_headers(self.api_key)) as resp:
            await self._raise_for_status(resp, "STT")
            payload = await resp.json()
        return str(payload.get("text", "")).strip()


class GeminiSTT(BaseAiohttpClient, STT):
    """Gemini generateContent audio-to-text transcription client via aiohttp."""

    vendor = GEMINI

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str | None = None,
        language: str | None = None,
        base_url: str | None = None,
        endpoint: str | None = None,
        session_factory: SessionFactory | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(session_factory=session_factory, timeout_s=timeout_s)
        self.api_key = api_key
        self.model = model or DEFAULT_TURN_BASED_STT_MODELS[Provider.GEMINI]
        self.language = language
        self.base_url = (base_url or DEFAULT_GEMINI_BASE_URL).rstrip("/")
        self.endpoint = endpoint

    def _url(self) -> str:
        if self.endpoint:
            return self.endpoint
        model_id = self.model.removeprefix("models/")
        return f"{self.base_url}/models/{model_id}:generateContent"

    async def transcribe(self, audio: bytes, *, sample_rate_hz: int = 16000) -> str:
        if not audio:
            return ""
        self._require_credentials()
        wav_bytes = pcm16_to_wav_bytes(audio, sample_rate_hz=sample_rate_hz)
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        lang_hint = f" Expected language: {self.language}." if self.language else ""
        prompt = (
            "Transcribe the sim racing driver's speech verbatim in its original language. "
            "Return only the transcript text, or an empty string if there is only silence or noise."
            + lang_hint
        )
        body: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {"inlineData": {"mimeType": "audio/wav", "data": b64}},
                    ],
                }
            ],
            "generationConfig": {"temperature": 0.0},
        }
        session = await self._get_session()
        async with session.post(self._url(), json=body, headers=self._json_headers()) as resp:
            await self._raise_for_status(resp, "STT")
            data = await resp.json()

        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        content = candidates[0].get("content") or {}
        parts = content.get("parts") or []
        texts = [str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("text")]
        return " ".join(texts).strip()


_CUDA_RUNTIME_ERROR_TOKENS = ("cublas", "cudnn", "cuda", "nvcuda", "libcud")
_CUDA_INSTALL_HINT = "Install the local-stt-cuda extra (pip install -e .[local-stt-cuda]) for GPU acceleration."
# Model names that transcribe in real time on a CPU; anything larger is worth a GPU.
_CPU_SIZED_MODELS = ("tiny", "base", "small")


def _wants_gpu(model_name: str) -> bool:
    """True for medium and larger models (medium, large-v3, turbo, distil-large, custom paths)."""
    name = model_name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    name = name.removeprefix("faster-whisper-").removeprefix("distil-")
    return not any(name == size or name.startswith(f"{size}.") or name.startswith(f"{size}-")
                   for size in _CPU_SIZED_MODELS)


def _cuda_device_count() -> int:
    try:
        import ctranslate2
    except ImportError:
        return 0
    try:
        return int(ctranslate2.get_cuda_device_count())
    except Exception:  # a broken driver install reports as an error, not zero
        return 0


def _auto_device(model_name: str, cuda_devices: int) -> tuple[str, str]:
    """Pick (device, compute_type) for device='auto'.

    Small models stay on the CPU: they load fast, keep up in real time, and leave the GPU
    to the game. Medium and larger use CUDA (float16) when a GPU is visible.
    """
    if _wants_gpu(model_name) and cuda_devices > 0:
        return "cuda", "float16"
    return "cpu", "int8"
_NVIDIA_DLL_HANDLES: list[Any] = []
_REGISTERED_DLL_DIRS: set[str] = set()


def _register_nvidia_dll_dirs() -> None:
    """Register pip-installed NVIDIA cublas/cudnn bin directories on Windows if present."""
    if os.name != "nt":
        return
    site_dirs: list[str] = []
    try:
        site_dirs.extend(site.getsitepackages())
    except Exception:
        pass
    try:
        user_site = site.getusersitepackages()
        if user_site:
            site_dirs.append(user_site)
    except Exception:
        pass

    current_path = os.environ.get("PATH", "")
    path_entries = {os.path.normcase(entry) for entry in current_path.split(os.pathsep) if entry}
    for sp in site_dirs:
        for pkg in ("cublas", "cudnn"):
            dll_dir = os.path.normpath(os.path.join(sp, "nvidia", pkg, "bin"))
            norm_key = os.path.normcase(dll_dir)
            if norm_key in _REGISTERED_DLL_DIRS or not os.path.isdir(dll_dir):
                continue
            if hasattr(os, "add_dll_directory"):
                _NVIDIA_DLL_HANDLES.append(os.add_dll_directory(dll_dir))
            if norm_key not in path_entries:
                os.environ["PATH"] = (
                    f"{dll_dir}{os.pathsep}{current_path}" if current_path else dll_dir
                )
                current_path = os.environ["PATH"]
                path_entries.add(norm_key)
            _REGISTERED_DLL_DIRS.add(norm_key)


def _is_cuda_runtime_error(exc: BaseException) -> bool:
    """Return True if exc looks like a missing/unusable CUDA runtime library error."""
    msg = str(exc).lower()
    return any(token in msg for token in _CUDA_RUNTIME_ERROR_TOKENS)


class FasterWhisperSTT(STT):
    """Optional local faster-whisper STT adapter loaded lazily on first use."""

    def __init__(
        self,
        *,
        model: str | None = None,
        language: str | None = None,
        device: str = "auto",
        compute_type: str = "default",
        cuda_device_count: Callable[[], int] = _cuda_device_count,
    ) -> None:
        self.model_name = model or "base"
        self._cuda_device_count = cuda_device_count
        self.language = language
        self.device = device
        self.compute_type = compute_type
        self._active_device: str = device
        self._active_compute_type: str = compute_type
        self._model: Any = None

    def _load_model(self, *, device: str, compute_type: str) -> Any:
        _register_nvidia_dll_dirs()
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise RuntimeError(
                "faster-whisper is required for voice.turn_based.stt.provider='faster_whisper'; "
                "install it with `pip install faster-whisper` or use provider 'gemini'/'openai'."
            ) from exc
        try:
            model = WhisperModel(
                self.model_name,
                device=device,
                compute_type=compute_type,
            )
        except Exception as exc:
            if isinstance(exc, RuntimeError) and _is_cuda_runtime_error(exc):
                raise  # the caller falls back to the CPU
            raise RuntimeError(
                f"Could not load the Faster Whisper model '{self.model_name}': {exc}. A model is downloaded the "
                "first time it is used; if that download did not finish, connect to the internet once so it can, "
                "or choose a model that is already downloaded."
            ) from exc
        self._model = model
        self._active_device = device
        self._active_compute_type = compute_type
        return model

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        device, compute_type = self.device, self.compute_type
        if device == "auto":
            _register_nvidia_dll_dirs()  # before ctranslate2 looks for a GPU
            device, auto_compute = _auto_device(self.model_name, self._cuda_device_count())
            if compute_type == "default":
                compute_type = auto_compute
            if device == "cpu" and _wants_gpu(self.model_name):
                logger.warning("faster-whisper: no CUDA GPU found for '%s'; running on the CPU. %s",
                               self.model_name, _CUDA_INSTALL_HINT)
        try:
            model = self._load_model(device=device, compute_type=compute_type)
        except RuntimeError as exc:
            if self.device == "auto" and device != "cpu" and _is_cuda_runtime_error(exc):
                logger.warning(
                    "faster-whisper CUDA runtime initialization failed (%s); "
                    "falling back to device='cpu', compute_type='int8'. %s",
                    exc, _CUDA_INSTALL_HINT,
                )
                return self._load_model(device="cpu", compute_type="int8")
            raise
        logger.info("faster-whisper '%s' loaded on %s (%s)", self.model_name, device, compute_type)
        return model

    def _run_transcribe(self, model: Any, samples: np.ndarray) -> str:
        kwargs: dict[str, Any] = {"vad_filter": True}
        if self.language:
            kwargs["language"] = self.language
        segments, _info = model.transcribe(samples, **kwargs)
        return " ".join(str(seg.text).strip() for seg in segments if str(seg.text).strip()).strip()

    def _transcribe_sync(self, audio: bytes, sample_rate_hz: int) -> str:
        pcm_16k = (
            resample_pcm16_mono(audio, sample_rate_hz, 16000)
            if sample_rate_hz != 16000
            else audio
        )
        samples = np.frombuffer(pcm_16k, dtype="<i2").astype(np.float32) / 32768.0
        model = self._ensure_model()
        try:
            return self._run_transcribe(model, samples)
        except RuntimeError as exc:
            if (
                self.device == "auto"
                and self._active_device != "cpu"
                and _is_cuda_runtime_error(exc)
            ):
                logger.warning(
                    "faster-whisper CUDA runtime failed during transcription (%s); "
                    "falling back to device='cpu', compute_type='int8'. %s",
                    exc, _CUDA_INSTALL_HINT,
                )
                model = self._load_model(device="cpu", compute_type="int8")
                return self._run_transcribe(model, samples)
            raise

    async def warm_up(self) -> None:
        """Load the model now rather than on the driver's first message (large models take seconds)."""
        await asyncio.to_thread(self._ensure_model)

    async def transcribe(self, audio: bytes, *, sample_rate_hz: int = 16000) -> str:
        if not audio:
            return ""
        return await asyncio.to_thread(self._transcribe_sync, audio, int(sample_rate_hz))
