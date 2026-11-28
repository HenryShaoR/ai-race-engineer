"""Three-stage streaming VoicePipeline (transcribe -> think + tool loop -> synthesize)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator, Callable, Mapping, Sequence

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.voice.base import (
    LLMClient,
    STT,
    TTS,
    TextDelta,
    ToolCall,
    Turn,
)
from racing.app.agent.voice.events import is_silence_only_text
from racing.app.agent.voice.turn_based.sentence_chunker import SentenceChunker
from racing.app.harness import Harness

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
        self._history_stt_timeout_s = max(0.05, float(history_stt_timeout_s))
        self._audio_io = audio_io
        self._harness = harness
        self._input_sample_rate_hz = int(input_sample_rate_hz)
        self._max_tool_rounds = int(max_tool_rounds)
        self._clock = clock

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
        t0 = self._clock()
        history_stt_task: asyncio.Task[str] | None = None
        history_stt_t0: float | None = None

        def _is_cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        if _is_cancelled():
            turn.cancelled = True
            turn.latency_ms["total_ms"] = 0.0
            return turn

        # Stage 1: transcribe
        if user_prompt is None and turn.text_in is None and turn.audio_in:
            if not self.llm.accepts_audio:
                assert self.stt is not None
                t_stt = self._clock()
                transcript = await self.stt.transcribe(
                    turn.audio_in,
                    sample_rate_hz=self._input_sample_rate_hz,
                )
                turn.latency_ms["stt_ms"] = round(
                    max(0.0, (self._clock() - t_stt) * 1000.0), 2
                )
                turn.text_in = transcript.strip() or None
                if _is_cancelled():
                    turn.cancelled = True
                    turn.latency_ms["total_ms"] = round(
                        max(0.0, (self._clock() - t0) * 1000.0), 2
                    )
                    return turn
                if turn.text_in is None:
                    logger.debug("STT returned empty transcript; skipping LLM/TTS stages")
                    turn.latency_ms["total_ms"] = round(
                        max(0.0, (self._clock() - t0) * 1000.0), 2
                    )
                    return turn
            elif self.history_stt is not None:
                history_stt_t0 = self._clock()
                history_stt_task = asyncio.create_task(
                    self.history_stt.transcribe(
                        turn.audio_in,
                        sample_rate_hz=self._input_sample_rate_hz,
                    )
                )

        # Build working message list for the LLM request
        working_messages: list[dict[str, Any]] = [dict(m) for m in messages]
        if user_prompt is not None:
            working_messages.append({"role": "user", "content": user_prompt})
        elif turn.text_in is not None or (self.llm.accepts_audio and turn.audio_in):
            parts: list[str] = []
            if user_prefix:
                parts.append(user_prefix)
            if turn.text_in:
                parts.append(turn.text_in)
            user_msg: dict[str, Any] = {
                "role": "user",
                "content": "\n".join(parts),
            }
            if self.llm.accepts_audio and turn.audio_in:
                user_msg["audio_in"] = turn.audio_in
                user_msg["sample_rate_hz"] = self._input_sample_rate_hz
            working_messages.append(user_msg)

        text_out_parts: list[str] = []
        audio_out_chunks: list[bytes] = []
        tool_ms = 0.0
        llm_first_token_ms: float | None = None
        first_audio_ms: float | None = None

        use_tts = not self.llm.emits_audio
        chunk_queue: asyncio.Queue[str | None] | None = (
            asyncio.Queue(maxsize=32) if use_tts else None
        )

        async def _chunk_iter() -> AsyncIterator[str]:
            assert chunk_queue is not None
            while True:
                item = await chunk_queue.get()
                if item is None:
                    break
                yield item

        async def _run_synthesize() -> None:
            nonlocal first_audio_ms
            assert self.tts is not None
            async for frame in self.tts.synthesize(_chunk_iter()):
                if _is_cancelled():
                    break
                if first_audio_ms is None:
                    first_audio_ms = max(0.0, (self._clock() - t0) * 1000.0)
                if frame.pcm_bytes:
                    audio_out_chunks.append(frame.pcm_bytes)
                    self._audio_io.play(frame)

        async def _run_think() -> None:
            nonlocal tool_ms, llm_first_token_ms, first_audio_ms
            total_emitted_sentences = 0
            try:
                for _round in range(self._max_tool_rounds):
                    if _is_cancelled():
                        break
                    chunker = SentenceChunker()
                    round_text_parts: list[str] = []
                    round_tool_calls: list[ToolCall] = []
                    round_emitted_sentences = 0

                    async for chunk in self.llm.stream(working_messages, tools):
                        if _is_cancelled():
                            break
                        if isinstance(chunk, TextDelta):
                            if chunk.text:
                                if llm_first_token_ms is None:
                                    llm_first_token_ms = max(0.0, (self._clock() - t0) * 1000.0)
                                round_text_parts.append(chunk.text)
                                text_out_parts.append(chunk.text)
                                if use_tts and chunk_queue is not None:
                                    for sentence in chunker.push(chunk.text):
                                        round_emitted_sentences += 1
                                        total_emitted_sentences += 1
                                        await chunk_queue.put(sentence)
                        elif isinstance(chunk, AudioFrame):
                            if first_audio_ms is None:
                                first_audio_ms = max(0.0, (self._clock() - t0) * 1000.0)
                            if chunk.pcm_bytes:
                                audio_out_chunks.append(chunk.pcm_bytes)
                                self._audio_io.play(chunk)
                        elif isinstance(chunk, ToolCall):
                            round_tool_calls.append(chunk)

                    if _is_cancelled():
                        break

                    if use_tts and chunk_queue is not None:
                        tail = chunker.flush()
                        if tail:
                            if round_emitted_sentences == 0 and is_silence_only_text(tail):
                                logger.debug(
                                    "Suppressing TTS for silence-only LLM output (%r)",
                                    tail,
                                )
                                if not round_tool_calls and total_emitted_sentences == 0:
                                    text_out_parts.clear()
                            else:
                                round_emitted_sentences += 1
                                total_emitted_sentences += 1
                                await chunk_queue.put(tail)

                    if not round_tool_calls:
                        break

                    assistant_msg: dict[str, Any] = {
                        "role": "assistant",
                        "content": "".join(round_text_parts),
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "name": tc.name,
                                "arguments": dict(tc.arguments),
                                **(
                                    {"thought_signature": tc.thought_signature}
                                    if tc.thought_signature
                                    else {}
                                ),
                            }
                            for tc in round_tool_calls
                        ],
                    }
                    working_messages.append(assistant_msg)

                    for tc in round_tool_calls:
                        if _is_cancelled():
                            break
                        t_tool = self._clock()
                        res = self._harness.call(tc.name, tc.arguments)
                        elapsed_ms = max(0.0, (self._clock() - t_tool) * 1000.0)
                        tool_ms += elapsed_ms
                        turn.tool_calls.append(
                            {
                                "name": tc.name,
                                "arguments": dict(tc.arguments),
                                "result": res.to_dict(),
                            }
                        )
                        working_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": json.dumps(res.to_dict(), separators=(",", ":")),
                            }
                        )
            finally:
                if chunk_queue is not None:
                    while chunk_queue.full():
                        try:
                            chunk_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    try:
                        chunk_queue.put_nowait(None)
                    except asyncio.QueueFull:
                        pass

        think_task = asyncio.create_task(_run_think())
        synth_task = asyncio.create_task(_run_synthesize()) if use_tts else None
        cancel_watch: asyncio.Task[bool] | None = (
            asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
        )

        active_tasks: list[asyncio.Task[Any]] = [think_task]
        if synth_task is not None:
            active_tasks.append(synth_task)

        try:
            if cancel_watch is not None:
                pipeline_future = asyncio.gather(*active_tasks)
                done, _ = await asyncio.wait(
                    {pipeline_future, cancel_watch},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancel_watch in done or _is_cancelled():
                    turn.cancelled = True
                    self._audio_io.flush_output()
                    for task in active_tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*active_tasks, return_exceptions=True)
                    try:
                        await pipeline_future
                    except BaseException:
                        pass
                else:
                    await pipeline_future
            else:
                await asyncio.gather(*active_tasks)
        except asyncio.CancelledError:
            turn.cancelled = True
            self._audio_io.flush_output()
            for task in active_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*active_tasks, return_exceptions=True)
            if history_stt_task is not None and not history_stt_task.done():
                history_stt_task.cancel()
            raise
        finally:
            if cancel_watch is not None and not cancel_watch.done():
                cancel_watch.cancel()
                try:
                    await cancel_watch
                except asyncio.CancelledError:
                    pass

        if history_stt_task is not None:
            if turn.cancelled:
                if not history_stt_task.done():
                    history_stt_task.cancel()
                    try:
                        await history_stt_task
                    except (asyncio.CancelledError, Exception):
                        pass
            else:
                try:
                    hist_tx = await asyncio.wait_for(
                        history_stt_task,
                        timeout=self._history_stt_timeout_s,
                    )
                    if history_stt_t0 is not None:
                        turn.latency_ms["history_stt_ms"] = round(
                            max(0.0, (self._clock() - history_stt_t0) * 1000.0), 2
                        )
                    if turn.text_in is None and hist_tx.strip():
                        turn.text_in = hist_tx.strip()
                except asyncio.TimeoutError:
                    if not history_stt_task.done():
                        history_stt_task.cancel()
                        try:
                            await history_stt_task
                        except (asyncio.CancelledError, Exception):
                            pass
                    logger.warning(
                        "Optional history_stt timed out after %.2fs; continuing without transcript",
                        self._history_stt_timeout_s,
                    )
                except Exception:
                    logger.warning("Optional history_stt failed", exc_info=True)

        turn.text_out = "".join(text_out_parts).strip() or None
        turn.audio_out = b"".join(audio_out_chunks) if audio_out_chunks else None
        turn.latency_ms["tool_ms"] = round(tool_ms, 2)
        if llm_first_token_ms is not None:
            turn.latency_ms["llm_first_token_ms"] = round(llm_first_token_ms, 2)
        if first_audio_ms is not None:
            turn.latency_ms["first_audio_ms"] = round(first_audio_ms, 2)
        turn.latency_ms["total_ms"] = round(max(0.0, (self._clock() - t0) * 1000.0), 2)
        return turn
