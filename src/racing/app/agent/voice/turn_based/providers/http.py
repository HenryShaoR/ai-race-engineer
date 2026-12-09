"""Shared aiohttp session helper, WAV wrapper, and SSE parser for turn-based providers."""

from __future__ import annotations

import io
import wave
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import aiohttp

SessionFactory = Callable[[], Any]


@dataclass(frozen=True)
class Vendor:
    """Who serves a provider: its config key, its name in errors and how it takes the API key."""

    key: str  # under voice.providers in config.yaml
    label: str
    auth_header: str
    auth_prefix: str = ""

    def auth_headers(self, api_key: str | None) -> dict[str, str]:
        return {self.auth_header: f"{self.auth_prefix}{api_key}"} if api_key else {}


GEMINI = Vendor("gemini", "Gemini", "x-goog-api-key")
OPENAI = Vendor("openai", "OpenAI", "Authorization", "Bearer ")
OLLAMA = Vendor("ollama", "Ollama", "Authorization", "Bearer ")
OPENROUTER = Vendor("openrouter", "OpenRouter", "Authorization", "Bearer ")


class Pcm16Aligner:
    """Re-chunks a byte stream into whole 16-bit samples, carrying an odd byte to the next chunk."""

    def __init__(self) -> None:
        self._remainder = b""

    def feed(self, data: bytes) -> bytes:
        buf = self._remainder + data
        usable = len(buf) - (len(buf) % 2)
        self._remainder = buf[usable:]
        return buf[:usable]


def pcm16_to_wav_bytes(
    pcm_bytes: bytes,
    *,
    sample_rate_hz: int = 16000,
    channels: int = 1,
    sample_width_bytes: int = 2,
) -> bytes:
    """Wrap raw PCM frames in an in-memory RIFF WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width_bytes)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


async def _iter_text(content: Any) -> AsyncIterator[str]:
    """The response body as text chunks with ``\r\n`` normalised to ``\n``."""
    chunks = content.iter_any() if hasattr(content, "iter_any") else content
    async for raw_chunk in chunks:
        text = raw_chunk if isinstance(raw_chunk, str) else bytes(raw_chunk).decode("utf-8", errors="replace")
        yield text.replace("\r\n", "\n")


class _SseEvent:
    """The ``data:`` lines of the event being read; a blank line ends it."""

    def __init__(self) -> None:
        self.data_lines: list[str] = []

    def feed(self, line: str) -> str | None:
        """Take one line; returns the event's data when the line ends a non-empty event."""
        if line == "":
            return self.take()
        if line.startswith("data:"):
            self.data_lines.append(line[5:].lstrip())
        return None  # comments (":") and other fields are ignored

    def take(self) -> str | None:
        if not self.data_lines:
            return None
        data = "\n".join(self.data_lines)
        self.data_lines.clear()
        return data


async def iter_sse_data(content: Any) -> AsyncIterator[str]:
    """Yield decoded SSE `data:` payload strings from an aiohttp streaming response body."""
    buf = ""
    event = _SseEvent()
    async for text in _iter_text(content):
        buf += text
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            data = event.feed(line)
            if data is not None:
                yield data
    for line in buf.split("\n") if buf else ():
        if line.startswith("data:"):
            event.feed(line)
    data = event.take()
    if data is not None:
        yield data


class ProviderHttpError(RuntimeError):
    """A provider answered with an HTTP error status."""

    def __init__(self, vendor: Vendor, what: str, status: int, body: str) -> None:
        super().__init__(f"{vendor.label} {what} error ({status}): {body}")
        self.status = status
        self.body = body


class BaseAiohttpClient:
    """Mixin managing a lazy aiohttp.ClientSession with optional test factory injection.

    Subclasses set ``vendor`` and the ``api_key`` / ``endpoint`` attributes.
    """

    vendor: Vendor
    api_key: str | None = None
    endpoint: str | None = None

    def __init__(
        self,
        *,
        session_factory: SessionFactory | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._session_factory = session_factory
        self._timeout_s = float(timeout_s)
        self._session: Any = None

    async def _get_session(self) -> Any:
        if self._session is not None and not getattr(self._session, "closed", False):
            return self._session
        if self._session_factory is not None:
            self._session = self._session_factory()
        else:
            timeout = aiohttp.ClientTimeout(total=self._timeout_s)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    def _require_credentials(self) -> None:
        if not self.api_key and not self.endpoint:
            raise RuntimeError(
                f"voice.providers.{self.vendor.key}.api_key is required in config.yaml for {type(self).__name__}"
            )

    def _json_headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", **self.vendor.auth_headers(self.api_key)}

    async def _raise_for_status(self, resp: Any, what: str) -> None:
        """Raise ProviderHttpError (``"<Vendor> <what> error (status): body"``) for an error response."""
        if resp.status >= 400:
            raise ProviderHttpError(self.vendor, what, resp.status, await resp.text())

    async def aclose(self) -> None:
        """Close the owned aiohttp session if open."""
        if self._session is not None and not getattr(self._session, "closed", False):
            await self._session.close()
        self._session = None
