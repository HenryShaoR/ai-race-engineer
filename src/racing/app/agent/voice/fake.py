"""Deterministic offline fakes for VoiceBackend, STT, LLMClient, and TTS."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Mapping, Sequence

import numpy as np

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.voice.base import (
    STT,
    TTS,
    LLMClient,
    StreamChunk,
    TextDelta,
    Turn,
    TurnSource,
    VoiceBackend,
)
from racing.app.agent.voice.events import event_turn
from racing.app.agent.voice.tool_executor import ToolExecutor
from racing.app.harness import EventRecord, Harness, ToolResult


def synthesize_tone_pcm(
    duration_ms: int = 120,
    *,
    sample_rate_hz: int = 16000,
    freq_hz: float = 440.0,
) -> bytes:
    """Generate deterministic 16-bit mono PCM sine-wave bytes for offline audio tests."""
    num_samples = max(1, int(round((duration_ms / 1000.0) * sample_rate_hz)))
    t = np.arange(num_samples, dtype=np.float32) / float(sample_rate_hz)
    wave_i16 = (np.sin(2.0 * np.pi * freq_hz * t) * 8000.0).astype("<i2")
    return wave_i16.tobytes()


@dataclass(frozen=True)
class ScriptedTurn:
    """Scripted offline response behavior for one FakeVoiceBackend driver_turn."""

    transcript: str = "radio check"
    tool_calls: tuple[tuple[str, dict[str, Any]], ...] = ()
    reply: str | None = None
    reply_fn: Callable[[list[ToolResult]], str] | None = None
    audio_duration_ms: int = 120
    chunk_count: int = 2
    chunk_delay_s: float = 0.0


class FakeVoiceBackend(VoiceBackend):
    """Offline VoiceBackend running real Harness.call tools and AudioIO playback."""

    provider_schema: str = "canonical"

    def __init__(
        self,
        harness: Harness,
        audio_io: AudioIO,
        *,
        scripted_turns: Sequence[ScriptedTurn] | None = None,
        sample_rate_hz: int = 16000,
        always_on_turn_bytes: int = 3200,
        event_audio_ms: int = 80,
        event_chunk_count: int = 1,
        event_chunk_delay_s: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``event_*`` shape how a proactive event's reply is played: its length and the chunks it
        streams in (several slow chunks leave time to interrupt it)."""
        self._harness = harness
        self._audio_io = audio_io
        self._script = deque(scripted_turns or ())
        self._sample_rate_hz = int(sample_rate_hz)
        self._always_on_turn_bytes = max(2, int(always_on_turn_bytes))
        self._event_audio_ms = int(event_audio_ms)
        self._event_chunk_count = max(1, int(event_chunk_count))
        self._event_chunk_delay_s = float(event_chunk_delay_s)
        self._clock = clock
        self.started: bool = False
        self.stopped: bool = False
        self.tools: list[dict[str, Any]] = []
        self.system_prompt: str = ""
        self.history: list[Turn] = []
        self.pending_context: list[EventRecord] = []
        self.cancel_count: int = 0
        self._cancelled: bool = False
        self._cancel_evt: asyncio.Event | None = None
        self._always_on_buf = bytearray()
        self._on_turn_complete: Callable[[Turn], None] | None = None

    def set_turn_callback(self, callback: Callable[[Turn], None] | None) -> None:
        """Register callback invoked when streamed always-on audio triggers a turn."""
        self._on_turn_complete = callback

    async def stream_audio(self, pcm_chunk: bytes, *, sample_rate_hz: int = 16000) -> None:
        """Accumulate live no-PTT audio chunks and emit a turn once turn threshold is met."""
        if not pcm_chunk:
            return
        chunk = (
            self._audio_io.resample(pcm_chunk, sample_rate_hz, self._sample_rate_hz)
            if sample_rate_hz != self._sample_rate_hz
            else pcm_chunk
        )
        self._always_on_buf.extend(chunk)
        if len(self._always_on_buf) >= self._always_on_turn_bytes:
            clip = bytes(self._always_on_buf)
            self._always_on_buf.clear()
            turn = await self.driver_turn(clip)
            if self._on_turn_complete is not None:
                self._on_turn_complete(turn)

    def enqueue_turn(self, turn: ScriptedTurn) -> None:
        """Queue an additional scripted driver turn response."""
        self._script.append(turn)

    async def start(self, tools: list[dict[str, Any]], system_prompt: str) -> None:
        self.tools = list(tools)
        self.system_prompt = system_prompt
        self.started = True
        self.stopped = False

    async def reset_session(self, tools: list[dict[str, Any]], system_prompt: str) -> None:
        self.tools = list(tools)
        self.system_prompt = system_prompt
        self.reset_count = getattr(self, "reset_count", 0) + 1

    def _tool_names(self) -> set[str]:
        names: set[str] = set()
        for entry in self.tools:
            if "name" in entry:
                names.add(str(entry["name"]))
            elif "function" in entry and isinstance(entry["function"], Mapping):
                names.add(str(entry["function"].get("name", "")))
        return names

    async def _sleep_interruptible(self, delay_s: float) -> bool:
        if delay_s <= 0:
            await asyncio.sleep(0)
            return self._cancelled
        evt = self._cancel_evt
        if evt is None:
            await asyncio.sleep(delay_s)
            return self._cancelled
        try:
            await asyncio.wait_for(evt.wait(), timeout=delay_s)
            return True
        except asyncio.TimeoutError:
            return self._cancelled

    async def _stream_pcm(
        self,
        total_pcm: bytes,
        *,
        chunk_count: int,
        chunk_delay_s: float,
    ) -> tuple[bytes, bool]:
        n_chunks = max(1, int(chunk_count))
        frame_bytes = 2
        approx = max(frame_bytes, len(total_pcm) // n_chunks)
        approx -= approx % frame_bytes
        if approx <= 0:
            approx = len(total_pcm)

        played = bytearray()
        offset = 0
        idx = 0
        while offset < len(total_pcm):
            if self._cancelled:
                return bytes(played), True
            end = len(total_pcm) if idx == n_chunks - 1 else min(len(total_pcm), offset + approx)
            piece = total_pcm[offset:end]
            offset = end
            idx += 1
            if piece:
                self._audio_io.play(AudioFrame(pcm_bytes=piece, sample_rate_hz=self._sample_rate_hz))
                played.extend(piece)
            if await self._sleep_interruptible(chunk_delay_s):
                return bytes(played), True
        return bytes(played), self._cancelled

    @staticmethod
    def _default_reply(transcript: str, results: list[ToolResult], context: list[EventRecord]) -> str:
        parts: list[str] = []
        if context:
            parts.append(f"Noted {len(context)} context event(s).")
        if results:
            for res in results:
                if res.available:
                    parts.append(f"Telemetry ok (age {res.data_age}s): {res.data}")
                else:
                    parts.append(f"Unavailable (age {res.data_age}s): {res.reason}")
        else:
            parts.append(f"Copy '{transcript}'.")
        return " ".join(parts)

    async def driver_turn(self, audio_clip: bytes) -> Turn:
        self._cancelled = False
        self._cancel_evt = asyncio.Event()

        context = list(self.pending_context)
        self.pending_context.clear()

        if self._script:
            spec = self._script.popleft()
        else:
            default_calls = (
                (("get_race_summary", {}),)
                if "get_race_summary" in self._tool_names()
                else ()
            )
            spec = ScriptedTurn(tool_calls=default_calls)

        t_start = self._clock()
        executed: list[dict[str, Any]] = []
        results: list[ToolResult] = []
        tool_ms_total = 0.0
        for tool_name, tool_args in spec.tool_calls:
            if self._cancelled:
                break
            call = ToolExecutor(self._harness, self._clock).call(tool_name, tool_args)
            tool_ms_total += call.elapsed_ms
            results.append(call.result)
            executed.append(call.to_turn_entry())

        if spec.reply_fn is not None:
            reply_text = spec.reply_fn(results)
        elif spec.reply is not None:
            reply_text = spec.reply
        else:
            reply_text = self._default_reply(spec.transcript, results, context)

        total_pcm = synthesize_tone_pcm(
            spec.audio_duration_ms,
            sample_rate_hz=self._sample_rate_hz,
        )
        first_audio_ms = max(0.0, (self._clock() - t_start) * 1000.0)
        played_pcm, was_cancelled = await self._stream_pcm(
            total_pcm,
            chunk_count=spec.chunk_count,
            chunk_delay_s=spec.chunk_delay_s,
        )
        total_ms = max(0.0, (self._clock() - t_start) * 1000.0)

        turn = Turn(
            audio_in=bytes(audio_clip),
            text_in=spec.transcript,
            text_out=reply_text,
            audio_out=played_pcm,
            tool_calls=executed,
            cancelled=was_cancelled,
            latency_ms={
                "first_audio_ms": round(first_audio_ms, 2),
                "tool_ms": round(tool_ms_total, 2),
                "total_ms": round(total_ms, 2),
            },
        )
        self.history.append(turn)
        self._cancel_evt = None
        return turn

    async def text_turn(self, text: str) -> Turn:
        self._cancelled = False
        turn = Turn(source=TurnSource.TEXT, text_in=text, text_out=f"Copy '{text}'.")
        self.history.append(turn)
        return turn

    async def say(self, text: str) -> Turn:
        turn = Turn(source=TurnSource.SAY, text_in=text, text_out=text)
        self.history.append(turn)
        return turn

    async def event_turn(self, event: EventRecord, *, respond: bool) -> Turn | None:
        if not respond:
            self.pending_context.append(event)
            return None

        self._cancelled = False
        self._cancel_evt = asyncio.Event()
        text_out = f"Event {event.type}: {event.payload}"
        total_pcm = synthesize_tone_pcm(self._event_audio_ms, sample_rate_hz=self._sample_rate_hz, freq_hz=660.0)
        played_pcm, was_cancelled = await self._stream_pcm(
            total_pcm,
            chunk_count=self._event_chunk_count,
            chunk_delay_s=self._event_chunk_delay_s,
        )
        turn = event_turn(event, text_out=text_out, audio_out=played_pcm, cancelled=was_cancelled)
        self.history.append(turn)
        self._cancel_evt = None
        return turn

    async def cancel(self) -> None:
        self._cancelled = True
        self.cancel_count += 1
        if self._cancel_evt is not None:
            self._cancel_evt.set()
        self._audio_io.flush_output()

    async def stop(self) -> None:
        await self.cancel()
        self.stopped = True


class FakeSTT(STT):
    """Deterministic offline STT returning scripted transcripts."""

    def __init__(self, transcripts: Sequence[str] | None = None, *, default: str = "box box") -> None:
        self._queue = deque(transcripts or ())
        self._default = default
        self.calls: list[tuple[int, int]] = []

    async def transcribe(self, audio: bytes, *, sample_rate_hz: int = 16000) -> str:
        self.calls.append((len(audio), sample_rate_hz))
        return self._queue.popleft() if self._queue else self._default


class FakeLLMClient(LLMClient):
    """Deterministic offline LLMClient yielding scripted StreamChunk sequences."""

    def __init__(
        self,
        responses: Sequence[Sequence[StreamChunk]] | None = None,
        *,
        accepts_audio: bool = False,
        emits_audio: bool = False,
    ) -> None:
        self.accepts_audio = accepts_audio
        self.emits_audio = emits_audio
        self._responses: deque[list[StreamChunk]] = deque(
            list(seq) for seq in (responses or ([TextDelta("Copy that.")],))
        )
        self.requests: list[tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]] = []

    async def stream(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> AsyncIterator[StreamChunk]:
        self.requests.append((list(messages), list(tools)))
        chunks = self._responses.popleft() if self._responses else [TextDelta("Copy that.")]
        for chunk in chunks:
            await asyncio.sleep(0)
            yield chunk


class FakeTTS(TTS):
    """Deterministic offline TTS yielding AudioFrames for non-empty text chunks."""

    def __init__(self, *, sample_rate_hz: int = 16000, duration_ms_per_chunk: int = 40) -> None:
        self.sample_rate_hz = int(sample_rate_hz)
        self.duration_ms_per_chunk = int(duration_ms_per_chunk)
        self.spoken_texts: list[str] = []

    async def synthesize(self, text_stream: AsyncIterator[str]) -> AsyncIterator[AudioFrame]:
        async for text in text_stream:
            if text:
                self.spoken_texts.append(text)
                yield AudioFrame(
                    pcm_bytes=synthesize_tone_pcm(
                        self.duration_ms_per_chunk,
                        sample_rate_hz=self.sample_rate_hz,
                    ),
                    sample_rate_hz=self.sample_rate_hz,
                )
