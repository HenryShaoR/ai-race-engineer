"""Concrete TTS providers (Gemini, OpenAI, and optional Piper)."""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, AsyncIterator

from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.voice.base import TTS
from racing.app.agent.voice.turn_based.providers.http import (
    BaseAiohttpClient,
    SessionFactory,
)

from racing.common.config import DEFAULT_TURN_BASED_TTS_MODELS

logger = logging.getLogger("racing.app.agent.voice.turn_based.tts")

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_RATE_RE = re.compile(r"rate=(\d+)", re.IGNORECASE)


def _parse_pcm_sample_rate(mime_type: str, default_hz: int = 24000) -> int:
    match = _RATE_RE.search(mime_type or "")
    if match:
        rate = int(match.group(1))
        if rate > 0:
            return rate
    return default_hz


class OpenAITTS(BaseAiohttpClient, TTS):
    """OpenAI /audio/speech streaming PCM16 TTS client via aiohttp."""

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str | None = None,
        voice: str | None = None,
        base_url: str | None = None,
        endpoint: str | None = None,
        sample_rate_hz: int = 24000,
        session_factory: SessionFactory | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(session_factory=session_factory, timeout_s=timeout_s)
        self.api_key = api_key
        self.model = model or DEFAULT_TURN_BASED_TTS_MODELS["openai"]
        self.voice = voice or "cedar"
        self.base_url = (base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        self.endpoint = endpoint
        self.sample_rate_hz = int(sample_rate_hz)

    def _url(self) -> str:
        return self.endpoint or f"{self.base_url}/audio/speech"

    async def synthesize(self, text_stream: AsyncIterator[str]) -> AsyncIterator[AudioFrame]:
        if not self.api_key and not self.endpoint:
            raise RuntimeError(
                "voice.providers.openai.api_key is required in config.yaml for OpenAITTS"
            )
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        session = await self._get_session()
        async for text in text_stream:
            cleaned = text.strip()
            if not cleaned:
                continue
            payload = {
                "model": self.model,
                "input": cleaned,
                "voice": self.voice,
                "response_format": "pcm",
            }
            async with session.post(self._url(), json=payload, headers=headers) as resp:
                if resp.status >= 400:
                    err_text = await resp.text()
                    raise RuntimeError(f"OpenAI TTS error ({resp.status}): {err_text}")
                remainder = b""
                async for chunk in resp.content.iter_chunked(4096):
                    if not chunk:
                        continue
                    buf = remainder + bytes(chunk)
                    usable = len(buf) - (len(buf) % 2)
                    remainder = buf[usable:]
                    if usable > 0:
                        yield AudioFrame(
                            pcm_bytes=buf[:usable],
                            sample_rate_hz=self.sample_rate_hz,
                            channels=1,
                        )


class GeminiTTS(BaseAiohttpClient, TTS):
    """Gemini generateContent audio-output TTS client via aiohttp."""

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str | None = None,
        voice: str | None = None,
        base_url: str | None = None,
        endpoint: str | None = None,
        sample_rate_hz: int = 24000,
        session_factory: SessionFactory | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(session_factory=session_factory, timeout_s=timeout_s)
        self.api_key = api_key
        self.model = model or DEFAULT_TURN_BASED_TTS_MODELS["gemini"]
        self.voice = voice or "Orus"
        self.base_url = (base_url or DEFAULT_GEMINI_BASE_URL).rstrip("/")
        self.endpoint = endpoint
        self.sample_rate_hz = int(sample_rate_hz)

    def _url(self) -> str:
        if self.endpoint:
            return self.endpoint
        model_id = self.model.removeprefix("models/")
        return f"{self.base_url}/models/{model_id}:generateContent"

    async def synthesize(self, text_stream: AsyncIterator[str]) -> AsyncIterator[AudioFrame]:
        if not self.api_key and not self.endpoint:
            raise RuntimeError(
                "voice.providers.gemini.api_key is required in config.yaml for GeminiTTS"
            )
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["x-goog-api-key"] = self.api_key

        session = await self._get_session()
        async for text in text_stream:
            cleaned = text.strip()
            if not cleaned:
                continue
            payload: dict[str, Any] = {
                "contents": [{"role": "user", "parts": [{"text": cleaned}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {"voiceName": self.voice}
                        }
                    },
                },
            }
            async with session.post(self._url(), json=payload, headers=headers) as resp:
                if resp.status >= 400:
                    err_text = await resp.text()
                    raise RuntimeError(f"Gemini TTS error ({resp.status}): {err_text}")
                data = await resp.json()

            candidates = data.get("candidates") or []
            if not candidates:
                continue
            parts = (candidates[0].get("content") or {}).get("parts") or []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                inline = part.get("inlineData")
                if not isinstance(inline, dict) or not inline.get("data"):
                    continue
                pcm = base64.b64decode(str(inline["data"]))
                usable = len(pcm) - (len(pcm) % 2)
                if usable <= 0:
                    continue
                rate = _parse_pcm_sample_rate(
                    str(inline.get("mimeType", "")),
                    default_hz=self.sample_rate_hz,
                )
                yield AudioFrame(
                    pcm_bytes=pcm[:usable],
                    sample_rate_hz=rate,
                    channels=1,
                )


class PiperTTS(TTS):
    """Optional local Piper TTS adapter (piper-tts Python package or piper CLI binary)."""

    def __init__(
        self,
        *,
        model: str | None = None,
        voice: str | None = None,
        sample_rate_hz: int = 22050,
    ) -> None:
        self.model = model or voice
        self.sample_rate_hz = int(sample_rate_hz)
        self._voice_obj: Any = None

    def _resolve_model_paths(self) -> tuple[str, str | None]:
        if not self.model or not str(self.model).strip():
            raise RuntimeError(
                "voice.turn_based.tts.model (path to .onnx Piper voice model) is required for provider='piper'."
            )
        raw = str(self.model).strip()
        lower = raw.lower()
        if lower.endswith(".onnx.json"):
            model_path = raw[:-5]
        elif lower.endswith(".onnx"):
            model_path = raw
        elif lower.endswith(".json"):
            candidate_onnx = f"{raw[:-5]}.onnx"
            model_path = candidate_onnx if Path(candidate_onnx).is_file() else raw
        else:
            voices_onnx = Path("assets") / "voices" / f"{raw}.onnx"
            if Path(f"{raw}.onnx").is_file():
                model_path = f"{raw}.onnx"
            elif Path(raw).is_file():
                model_path = raw
            elif voices_onnx.is_file():
                model_path = str(voices_onnx)
            else:
                model_path = raw

        config_path: str | None = None
        if Path(f"{model_path}.json").is_file():
            config_path = f"{model_path}.json"
        elif model_path.lower().endswith(".onnx") and Path(f"{model_path[:-5]}.json").is_file():
            config_path = f"{model_path[:-5]}.json"
        return model_path, config_path

    def _synthesize_sync(self, text: str) -> AudioFrame:
        model_path, config_path = self._resolve_model_paths()
        try:
            from piper.voice import PiperVoice

            if self._voice_obj is None:
                if config_path is not None:
                    self._voice_obj = PiperVoice.load(model_path, config_path=config_path)
                else:
                    self._voice_obj = PiperVoice.load(model_path)
            pcm_chunks = [chunk.audio_int16_bytes for chunk in self._voice_obj.synthesize(text)]
            rate = int(getattr(self._voice_obj.config, "sample_rate", self.sample_rate_hz))
            return AudioFrame(pcm_bytes=b"".join(pcm_chunks), sample_rate_hz=rate, channels=1)
        except ImportError:
            piper_bin = shutil.which("piper")
            if piper_bin is None:
                raise RuntimeError(
                    "piper-tts is not installed and 'piper' binary was not found on PATH; "
                    "install `piper-tts` or use provider 'gemini'/'openai'."
                )
            cmd = [piper_bin, "--model", model_path, "--output_raw"]
            if config_path is not None:
                cmd.extend(["--config", config_path])
            proc = subprocess.run(
                cmd,
                input=text.encode("utf-8"),
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"Piper CLI TTS failed ({proc.returncode}): {err}")
            usable = len(proc.stdout) - (len(proc.stdout) % 2)
            return AudioFrame(
                pcm_bytes=proc.stdout[:usable],
                sample_rate_hz=self.sample_rate_hz,
                channels=1,
            )

    async def synthesize(self, text_stream: AsyncIterator[str]) -> AsyncIterator[AudioFrame]:
        async for text in text_stream:
            cleaned = text.strip()
            if not cleaned:
                continue
            frame = await asyncio.to_thread(self._synthesize_sync, cleaned)
            if frame.pcm_bytes:
                yield frame
