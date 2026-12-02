"""Abstract voice interfaces (VoiceBackend, STT, LLMClient, TTS) and Turn types."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from racing.app.agent.audio.player import AudioFrame
from racing.app.harness import EventRecord, ToolSchema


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
    thought_signature: str | None = None


StreamChunk = TextDelta | AudioFrame | ToolCall


class TurnSource(StrEnum):
    """What started a turn."""

    DRIVER = "driver"  # push-to-talk or always-on speech
    CALLOUT = "callout"  # a fixed pre-recorded callout
    EVENT = "event"  # a proactive event the model speaks about
    TEXT = "text"  # a message the driver typed (the GUI's text chat)
    SAY = "say"  # a voice test: the given words read out (the GUI's "Say this")


@dataclass
class Turn:
    """Single completed or cancelled driver/proactive voice interaction turn."""

    source: TurnSource = TurnSource.DRIVER
    # An optional proactive event (a routine lap, a position change): the model may stay silent.
    optional: bool = False
    audio_in: bytes | None = None
    text_in: str | None = None
    text_out: str | None = None
    audio_out: bytes | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    cancelled: bool = False
    latency_ms: dict[str, float] = field(default_factory=dict)
    event_id: int | None = None  # the event a callout or proactive turn spoke about


# A voice with no separate text-to-speech (realtime, or a model that speaks itself) is asked to read.
SAY_PROMPT = "Voice test from the GUI. Read the following out exactly, word for word, and say nothing else:\n{text}"


async def one_chunk(text: str) -> AsyncIterator[str]:
    yield text


class VoiceBackend(ABC):
    """Primary abstraction separating RaceEngineerAgent from realtime or turn-based providers."""

    provider_schema: str = ToolSchema.CANONICAL

    def set_turn_callback(self, callback: Callable[[Turn], None] | None) -> None:
        """Register optional callback invoked when an always-on server-VAD turn completes."""
        return None

    async def stream_audio(self, pcm_chunk: bytes, *, sample_rate_hz: int = 16000) -> None:
        """Stream live microphone PCM chunks when running without push-to-talk gating."""
        raise NotImplementedError(f"{type(self).__name__} does not support live no-PTT streaming")

    @abstractmethod
    async def start(self, tools: list[dict[str, Any]], system_prompt: str) -> None:
        """Initialize backend session state with available tools and prompt."""

    async def reset_session(self, tools: list[dict[str, Any]], system_prompt: str) -> None:
        """Forget the conversation so far and continue with new tools and prompt (a new race session)."""
        return None

    def set_system_prompt(self, system_prompt: str) -> None:
        """Use ``system_prompt`` from the next turn on, keeping the conversation."""
        return None

    async def prewarm(self) -> None:
        """Get the connection ready ahead of a turn (the driver just pressed push-to-talk)."""
        return None

    async def maybe_resync(self) -> bool:
        """Refresh an ageing session while idle; True when it did."""
        return False

    def model_identity(self) -> tuple[str, str | None]:
        """(provider, model) for conversation records."""
        return self.provider_schema or type(self).__name__, None

    @abstractmethod
    async def driver_turn(self, audio_clip: bytes) -> Turn:
        """Process a driver push-to-talk audio clip through tools and audio output."""

    @abstractmethod
    async def event_turn(self, event: EventRecord, *, respond: bool) -> Turn | None:
        """Inject a telemetry event silently (respond=False) or request a spoken response."""

    async def text_turn(self, text: str) -> Turn:
        """Answer a typed driver message, out loud like a spoken one."""
        raise NotImplementedError(f"{type(self).__name__} does not take typed messages")

    async def say(self, text: str) -> Turn:
        """Read ``text`` out in the engineer's voice (a voice test)."""
        raise NotImplementedError(f"{type(self).__name__} cannot read text out")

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

    async def warm_up(self) -> None:
        """Get ready before the first transcription (e.g. load a local model). Raises when it cannot."""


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
