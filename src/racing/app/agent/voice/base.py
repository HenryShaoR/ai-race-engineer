"""Abstract voice interfaces (VoiceBackend, STT, LLMClient, TTS) and Turn types."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Mapping, Sequence

from racing.app.agent.audio.player import AudioFrame
from racing.common.canonical import EventRecord


@dataclass(frozen=True)
class TextDelta:
    """Streaming incremental assistant text delta."""

    text: str


@dataclass(frozen=True)
class ToolCall:
    """Tool call emitted by a model stream."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


StreamChunk = TextDelta | AudioFrame | ToolCall


@dataclass
class Turn:
    """Single completed or cancelled driver/proactive voice interaction turn."""

    audio_in: bytes | None = None
    text_in: str | None = None
    text_out: str | None = None
    audio_out: bytes | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    cancelled: bool = False


class VoiceBackend(ABC):
    """Primary abstraction separating RaceEngineerAgent from realtime or turn-based providers."""

    provider_schema: str = "canonical"

    @abstractmethod
    async def start(self, tools: list[dict[str, Any]], system_prompt: str) -> None:
        """Initialize backend session state with available tools and prompt."""

    @abstractmethod
    async def driver_turn(self, audio_clip: bytes) -> Turn:
        """Process a driver push-to-talk audio clip through tools and audio output."""

    @abstractmethod
    async def event_turn(self, event: EventRecord, *, respond: bool) -> Turn | None:
        """Inject a telemetry event silently (respond=False) or request a spoken response."""

    @abstractmethod
    async def cancel(self) -> None:
        """Cancel any active backend response and flush queued playback."""

    @abstractmethod
    async def stop(self) -> None:
        """Shut down the backend session cleanly."""


class STT(ABC):
    """Speech-to-text abstraction preserved for the turn-based extension."""

    @abstractmethod
    async def transcribe(self, audio: bytes, *, sample_rate_hz: int = 16000) -> str:
        """Transcribe raw mono PCM16 audio into text."""


class LLMClient(ABC):
    """Streaming LLM abstraction preserved for the turn-based extension."""

    accepts_audio: bool = False
    emits_audio: bool = False

    @abstractmethod
    def stream(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> AsyncIterator[StreamChunk]:
        """Yield incremental TextDelta, AudioFrame, or ToolCall chunks."""


class TTS(ABC):
    """Text-to-speech abstraction preserved for the turn-based extension."""

    @abstractmethod
    def synthesize(self, text_stream: AsyncIterator[str]) -> AsyncIterator[AudioFrame]:
        """Synthesize an incoming text stream into AudioFrames."""
