"""Shared aiohttp session helper, WAV wrapper, and SSE parser for turn-based providers."""

from __future__ import annotations

import io
import wave
from typing import Any, AsyncIterator, Callable

import aiohttp

SessionFactory = Callable[[], Any]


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


async def iter_sse_data(content: Any) -> AsyncIterator[str]:  # noqa: C901
    """Yield decoded SSE `data:` payload strings from an aiohttp streaming response body."""
    buf = ""
    data_lines: list[str] = []

    async def _iter_chunks() -> AsyncIterator[bytes]:
        if hasattr(content, "iter_any"):
            async for chunk in content.iter_any():
                yield chunk
        else:
            async for chunk in content:
                yield chunk

    async for raw_chunk in _iter_chunks():
        if isinstance(raw_chunk, str):
            text_chunk = raw_chunk
        else:
            text_chunk = bytes(raw_chunk).decode("utf-8", errors="replace")
        buf += text_chunk.replace("\r\n", "\n")

        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            if line == "":
                if data_lines:
                    yield "\n".join(data_lines)
                    data_lines.clear()
                continue
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())

    if buf:
        for line in buf.split("\n"):
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
    if data_lines:
        yield "\n".join(data_lines)


class BaseAiohttpClient:
    """Mixin managing a lazy aiohttp.ClientSession with optional test factory injection."""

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

    async def aclose(self) -> None:
        """Close the owned aiohttp session if open."""
        if self._session is not None and not getattr(self._session, "closed", False):
            await self._session.close()
        self._session = None
