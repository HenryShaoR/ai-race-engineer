"""Three-stage streaming VoicePipeline (transcribe -> think + tool loop -> synthesize)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import Any

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.voice.base import (
    STT,
    TTS,
    LLMClient,
    TextDelta,
    ToolCall,
    Turn,
)
from racing.app.agent.voice.events import is_silence_only_text, to_llm_json
from racing.app.agent.voice.tool_executor import ToolExecutor
from racing.app.agent.voice.turn_based.sentence_chunker import SentenceChunker
from racing.app.harness import Harness
from racing.common.units import elapsed_ms

logger = logging.getLogger("racing.app.agent.voice.turn_based.pipeline")


class VoicePipeline:
    """Template-method turn pipeline supporting Levels 1-3 behind STT, LLMClient, and TTS."""

    def __init__(
        self,
        stt: STT | None,
        llm: LLMClient,
        tts: TTS | None,
        audio_io: AudioIO,
        harness: Harness,
        *,
        history_stt: STT | None = None,
        history_stt_timeout_s: float = 10.0,
        input_sample_rate_hz: int = 16000,
        max_tool_rounds: int = 6,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not llm.accepts_audio and stt is None:
            raise ValueError("STT is required when LLMClient.accepts_audio is False")
        if not llm.emits_audio and tts is None:
            raise ValueError("TTS is required when LLMClient.emits_audio is False")
        if max_tool_rounds < 1:
            raise ValueError("max_tool_rounds must be >= 1")

        self.stt = stt
        self.llm = llm
        self.tts = tts
        self.history_stt = history_stt
        self.history_stt_timeout_s = max(0.05, float(history_stt_timeout_s))
        self.audio_io = audio_io
        self.harness = harness
        self.input_sample_rate_hz = int(input_sample_rate_hz)
        self.max_tool_rounds = int(max_tool_rounds)
        self.clock = clock

    async def run_turn(
        self,
        turn: Turn,
        *,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        user_prompt: str | None = None,
        user_prefix: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> Turn:
        """Execute transcribe -> think (with tool loop) -> synthesize for a single Turn."""
        run = _TurnRun(self, turn, tools=tools, cancel_event=cancel_event)
        if run.cancelled():
            turn.cancelled = True
            turn.latency_ms["total_ms"] = 0.0
            return turn
        if user_prompt is None and turn.text_in is None and turn.audio_in:
            if not self.llm.accepts_audio:
                if not await run.transcribe():
                    return run.finish_early()
            elif self.history_stt is not None:
                run.start_history_stt()
        run.build_messages(messages, user_prompt=user_prompt, user_prefix=user_prefix)
        await run.run_stages()
        await run.collect_history_transcript()
        return run.finish()


class _TurnRun:
    """One turn's state, shared by the think and synthesize stages that run concurrently."""

    def __init__(
        self,
        pipeline: VoicePipeline,
        turn: Turn,
        *,
        tools: Sequence[Mapping[str, Any]],
        cancel_event: asyncio.Event | None,
    ) -> None:
        self.p = pipeline
        self.turn = turn
        self.tools = tools
        self.cancel_event = cancel_event
        self.t0 = pipeline.clock()
        self.messages: list[dict[str, Any]] = []
        self.text_out_parts: list[str] = []
        self.audio_out_chunks: list[bytes] = []
        self.tool_ms = 0.0
        self.llm_first_token_ms: float | None = None
        self.first_audio_ms: float | None = None
        self.use_tts = not pipeline.llm.emits_audio
        self.chunks: asyncio.Queue[str | None] | None = asyncio.Queue(maxsize=32) if self.use_tts else None
        self.history_task: asyncio.Task[str] | None = None
        self.history_t0: float | None = None

    # ------------------------------------------------------------------ helpers

    def cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _since_start_ms(self) -> float:
        return elapsed_ms(self.t0, self.p.clock())

    def _play(self, frame: AudioFrame) -> None:
        if self.first_audio_ms is None:
            self.first_audio_ms = self._since_start_ms()
        if frame.pcm_bytes:
            self.audio_out_chunks.append(frame.pcm_bytes)
            self.p.audio_io.play(frame)

    # ------------------------------------------------------------------ stage 1: transcribe

    async def transcribe(self) -> bool:
        """Transcribe the driver's audio; False when the turn ends here (cancelled or empty)."""
        stt = self.p.stt
        assert stt is not None
        t_stt = self.p.clock()
        transcript = await stt.transcribe(self.turn.audio_in, sample_rate_hz=self.p.input_sample_rate_hz)
        self.turn.latency_ms["stt_ms"] = round(elapsed_ms(t_stt, self.p.clock()), 2)
        self.turn.text_in = transcript.strip() or None
        if self.cancelled():
            self.turn.cancelled = True
            return False
        if self.turn.text_in is None:
            logger.debug("STT returned empty transcript; skipping LLM/TTS stages")
            return False
        return True

    def start_history_stt(self) -> None:
        """Audio goes straight to the LLM; transcribe it alongside, for the history only."""
        assert self.p.history_stt is not None
        self.history_t0 = self.p.clock()
        self.history_task = asyncio.create_task(
            self.p.history_stt.transcribe(self.turn.audio_in, sample_rate_hz=self.p.input_sample_rate_hz)
        )

    def build_messages(
        self, messages: Sequence[Mapping[str, Any]], *, user_prompt: str | None, user_prefix: str | None
    ) -> None:
        turn, llm = self.turn, self.p.llm
        self.messages = [dict(m) for m in messages]
        if user_prompt is not None:
            self.messages.append({"role": "user", "content": user_prompt})
        elif turn.text_in is not None or (llm.accepts_audio and turn.audio_in):
            parts = [part for part in (user_prefix, turn.text_in) if part]
            user_msg: dict[str, Any] = {"role": "user", "content": "\n".join(parts)}
            if llm.accepts_audio and turn.audio_in:
                user_msg["audio_in"] = turn.audio_in
                user_msg["sample_rate_hz"] = self.p.input_sample_rate_hz
            self.messages.append(user_msg)

    # ------------------------------------------------------------------ stage 2: think and tools

    async def think(self) -> None:
        try:
            emitted = 0  # sentences sent to TTS over all rounds
            for _round in range(self.p.max_tool_rounds):
                if self.cancelled():
                    break
                text, calls, emitted = await self._stream_round(emitted)
                if self.cancelled() or not calls:
                    break
                self._run_tools(text, calls)
        finally:
            self._close_chunks()

    async def _stream_round(self, emitted: int) -> tuple[str, list[ToolCall], int]:
        """Stream one LLM response: text to the chunker, audio to the speaker, tool calls collected."""
        chunker = SentenceChunker()
        round_text: list[str] = []
        calls: list[ToolCall] = []
        round_emitted = 0
        async for chunk in self.p.llm.stream(self.messages, self.tools):
            if self.cancelled():
                break
            if isinstance(chunk, TextDelta) and chunk.text:
                round_text.append(chunk.text)
                sent = await self._on_text(chunk.text, chunker)
                round_emitted += sent
                emitted += sent
            elif isinstance(chunk, AudioFrame):
                self._play(chunk)
            elif isinstance(chunk, ToolCall):
                calls.append(chunk)
        if not self.cancelled():
            emitted += await self._flush_tail(chunker, round_emitted=round_emitted, emitted=emitted, calls=calls)
        return "".join(round_text), calls, emitted

    async def _on_text(self, text: str, chunker: SentenceChunker) -> int:
        """Record a text delta and queue its complete sentences for TTS; returns how many."""
        if self.llm_first_token_ms is None:
            self.llm_first_token_ms = self._since_start_ms()
        self.text_out_parts.append(text)
        if self.chunks is None:
            return 0
        sentences = chunker.push(text)
        for sentence in sentences:
            await self.chunks.put(sentence)
        return len(sentences)

    async def _flush_tail(
        self, chunker: SentenceChunker, *, round_emitted: int, emitted: int, calls: list[ToolCall]
    ) -> int:
        """Queue the round's unfinished sentence, unless the whole reply is a silence marker."""
        if self.chunks is None:
            return 0
        tail = chunker.flush()
        if not tail:
            return 0
        if round_emitted == 0 and is_silence_only_text(tail):
            logger.debug("Suppressing TTS for silence-only LLM output (%r)", tail)
            if not calls and emitted == 0:
                self.text_out_parts.clear()
            return 0
        await self.chunks.put(tail)
        return 1

    def _run_tools(self, text: str, calls: list[ToolCall]) -> None:
        self.messages.append({
            "role": "assistant",
            "content": text,
            "tool_calls": [
                {
                    "id": tc.id,
                    "name": tc.name,
                    "arguments": dict(tc.arguments),
                    **({"thought_signature": tc.thought_signature} if tc.thought_signature else {}),
                }
                for tc in calls
            ],
        })
        executor = ToolExecutor(self.p.harness, self.p.clock)
        for tc in calls:
            if self.cancelled():
                break
            call = executor.call(tc.name, tc.arguments)
            self.tool_ms += call.elapsed_ms
            self.turn.tool_calls.append(call.to_turn_entry())
            self.messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "name": tc.name,
                "content": to_llm_json(call.result.to_dict()),
            })

    def _close_chunks(self) -> None:
        """End the TTS stream, dropping queued sentences if it is full (the turn is over)."""
        if self.chunks is None:
            return
        while self.chunks.full():
            try:
                self.chunks.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            self.chunks.put_nowait(None)
        except asyncio.QueueFull:
            pass

    # ------------------------------------------------------------------ stage 3: synthesize

    async def _sentences(self) -> AsyncIterator[str]:
        assert self.chunks is not None
        while True:
            item = await self.chunks.get()
            if item is None:
                break
            yield item

    async def synthesize(self) -> None:
        assert self.p.tts is not None
        async for frame in self.p.tts.synthesize(self._sentences()):
            if self.cancelled():
                break
            self._play(frame)

    # ------------------------------------------------------------------ running the stages

    async def run_stages(self) -> None:
        """Think and synthesize concurrently; a cancel event stops both and flushes the speaker."""
        tasks: list[asyncio.Task[Any]] = [asyncio.create_task(self.think())]
        if self.use_tts:
            tasks.append(asyncio.create_task(self.synthesize()))
        cancel_watch = asyncio.create_task(self.cancel_event.wait()) if self.cancel_event is not None else None
        try:
            if cancel_watch is None:
                await asyncio.gather(*tasks)
                return
            pipeline = asyncio.gather(*tasks)
            done, _ = await asyncio.wait({pipeline, cancel_watch}, return_when=asyncio.FIRST_COMPLETED)
            if cancel_watch in done or self.cancelled():
                await self._stop(tasks)
                try:
                    await pipeline
                except BaseException:
                    pass
            else:
                await pipeline
        except asyncio.CancelledError:
            await self._stop(tasks)
            if self.history_task is not None and not self.history_task.done():
                self.history_task.cancel()
            raise
        finally:
            if cancel_watch is not None and not cancel_watch.done():
                cancel_watch.cancel()
                try:
                    await cancel_watch
                except asyncio.CancelledError:
                    pass

    async def _stop(self, tasks: list[asyncio.Task[Any]]) -> None:
        self.turn.cancelled = True
        self.p.audio_io.flush_output()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def collect_history_transcript(self) -> None:
        task = self.history_task
        if task is None:
            return
        if self.turn.cancelled:
            await _cancel_quietly(task)
            return
        timeout_s = self.p.history_stt_timeout_s
        try:
            transcript = await asyncio.wait_for(task, timeout=timeout_s)
            if self.history_t0 is not None:
                self.turn.latency_ms["history_stt_ms"] = round(
                    elapsed_ms(self.history_t0, self.p.clock()), 2
                )
            if self.turn.text_in is None and transcript.strip():
                self.turn.text_in = transcript.strip()
        except TimeoutError:
            await _cancel_quietly(task)
            logger.warning("Optional history_stt timed out after %.2fs; continuing without transcript", timeout_s)
        except Exception:
            logger.warning("Optional history_stt failed", exc_info=True)

    # ------------------------------------------------------------------ result

    def finish_early(self) -> Turn:
        self.turn.latency_ms["total_ms"] = round(self._since_start_ms(), 2)
        return self.turn

    def finish(self) -> Turn:
        turn = self.turn
        turn.text_out = "".join(self.text_out_parts).strip() or None
        turn.audio_out = b"".join(self.audio_out_chunks) if self.audio_out_chunks else None
        turn.latency_ms["tool_ms"] = round(self.tool_ms, 2)
        if self.llm_first_token_ms is not None:
            turn.latency_ms["llm_first_token_ms"] = round(self.llm_first_token_ms, 2)
        if self.first_audio_ms is not None:
            turn.latency_ms["first_audio_ms"] = round(self.first_audio_ms, 2)
        turn.latency_ms["total_ms"] = round(self._since_start_ms(), 2)
        return turn


async def _cancel_quietly(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
