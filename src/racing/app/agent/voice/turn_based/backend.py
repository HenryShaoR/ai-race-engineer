"""TurnBasedBackend implementing VoiceBackend over VoicePipeline, history, and compaction."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.voice.base import SAY_PROMPT, Turn, TurnSource, VoiceBackend, one_chunk
from racing.app.agent.voice.events import (
    build_race_context_snapshot,
    event_turn,
    format_proactive_event_prompt,
    is_silent_optional_turn,
    to_llm_json,
)
from racing.app.agent.voice.turn_based.pipeline import VoicePipeline
from racing.app.harness import EventRecord, Harness, ToolSchema
from racing.common.config import TurnBasedConfig
from racing.common.units import elapsed_ms

logger = logging.getLogger("racing.app.agent.voice.turn_based")


class TurnBasedBackend(VoiceBackend):
    """App-owned conversation VoiceBackend running STT -> streaming LLM -> TTS per turn."""

    def __init__(
        self,
        pipeline: VoicePipeline,
        harness: Harness,
        audio_io: AudioIO,
        *,
        config: TurnBasedConfig | None = None,
        provider_schema: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.pipeline = pipeline
        self._harness = harness
        self._audio_io = audio_io
        self.config = config or TurnBasedConfig()
        self.provider_schema = provider_schema or getattr(pipeline.llm, "provider_schema", ToolSchema.CANONICAL)
        self._clock = clock

        self._tools: list[dict[str, Any]] = []
        self._system_prompt: str = ""
        self._history: list[dict[str, Any]] = []
        self._evicted_digest: list[str] = []
        self._compaction_summary: str | None = None
        self._pending_context: list[tuple[EventRecord, float]] = []
        self.history: list[Turn] = []
        self.compaction_count: int = 0

        self._started: bool = False
        self._stopped: bool = False
        self._turn_lock = asyncio.Lock()
        self._active_cancel_event: asyncio.Event | None = None
        self._active_task: asyncio.Task[Turn] | None = None

    @property
    def conversation_messages(self) -> list[dict[str, Any]]:
        """Return a copy of the transcript-only rolling conversation history."""
        return [dict(m) for m in self._history]

    @property
    def is_started(self) -> bool:
        """Return True after start() completes and before stop()."""
        return self._started

    @property
    def pending_context_count(self) -> int:
        """Number of buffered silent events currently waiting for the next driver turn."""
        return len(self._pending_context)

    @property
    def compaction_summary(self) -> str | None:
        """Latest compacted summary + live race state, if compaction has run."""
        return self._compaction_summary

    def set_system_prompt(self, system_prompt: str) -> None:
        self._system_prompt = system_prompt

    def model_identity(self) -> tuple[str, str | None]:
        return self.config.llm.provider, self.config.llm.model

    async def start(self, tools: list[dict[str, Any]], system_prompt: str) -> None:
        self._tools = list(tools)
        self._system_prompt = system_prompt
        self._started = True
        self._stopped = False
        await self._warm_up_stt()

    async def _warm_up_stt(self) -> None:
        """Load speech-to-text now. On failure the engineer still runs (callouts work) and the driver's
        next message tries again; the error is logged here, at startup, instead of mid-race."""
        for stt in (getattr(self.pipeline, "stt", None), getattr(self.pipeline, "history_stt", None)):
            if stt is None:
                continue
            try:
                await stt.warm_up()
            except Exception:
                logger.exception("Speech-to-text is not ready; push-to-talk messages will fail until it is")

    async def reset_session(self, tools: list[dict[str, Any]], system_prompt: str) -> None:
        self._tools = list(tools)
        self._system_prompt = system_prompt
        self._history = []
        self._evicted_digest = []
        self._compaction_summary = None
        self._pending_context = []
        logger.info("Turn-based conversation reset for a new session")

    def _prune_pending_context(self, now_s: float) -> None:
        if not self._pending_context:
            return
        ttl_s = self.config.pending_context_ttl_s
        kept: list[tuple[EventRecord, float]] = []
        for ev, inserted_at in self._pending_context:
            if ev.is_expired(now_s) or (now_s - inserted_at) > ttl_s:
                continue
            kept.append((ev, inserted_at))
        self._pending_context = kept

    def _drain_pending_context_prefix(self, now_s: float) -> str | None:
        self._prune_pending_context(now_s)
        if not self._pending_context:
            return None
        lines = [
            f"- [{ev.type}] (lap={ev.lap}, critical={ev.critical}): {to_llm_json(ev.payload)}"
            for ev, _ in self._pending_context
        ]
        self._pending_context.clear()
        return "[Silent background events since last turn]\n" + "\n".join(lines)

    def _build_messages(self) -> list[dict[str, Any]]:
        msgs: list[dict[str, Any]] = []
        if self._system_prompt:
            msgs.append({"role": "system", "content": self._system_prompt})
        if self._compaction_summary:
            msgs.append({"role": "system", "content": self._compaction_summary})
        msgs.extend(dict(m) for m in self._history)
        return msgs

    def _history_char_count(self) -> int:
        return sum(len(str(m.get("content", ""))) for m in self._history)

    def _should_compact(self) -> bool:
        return (
            len(self._history) > self.config.max_history_turns * 2
            or self._history_char_count() > self.config.max_history_chars
        )

    def _compact_history(self) -> None:
        keep_msgs = self.config.keep_recent_turns * 2
        evicted: list[dict[str, Any]] = []
        if keep_msgs == 0:
            evicted = list(self._history)
            self._history = []
        elif len(self._history) > keep_msgs:
            evicted = self._history[:-keep_msgs]
            self._history = self._history[-keep_msgs:]

        while self._history_char_count() > self.config.max_history_chars and len(self._history) > 2:
            evicted.append(self._history.pop(0))

        for msg in evicted:
            role = str(msg.get("role", "user")).capitalize()
            content = " ".join(str(msg.get("content", "")).split())
            if content:
                if len(content) > 160:
                    content = content[:157] + "..."
                self._evicted_digest.append(f"{role}: {content}")
        if len(self._evicted_digest) > 12:
            self._evicted_digest = self._evicted_digest[-12:]

        snapshot = build_race_context_snapshot(self._harness)
        digest_text = " | ".join(self._evicted_digest) if self._evicted_digest else "(none)"
        self._compaction_summary = (
            "[Compacted earlier conversation and refreshed race context — do not repeat unless asked]\n"
            f"Earlier turns: {digest_text}\n"
            f"Live race snapshot: {to_llm_json(snapshot)}"
        )
        self.compaction_count += 1
        logger.info(
            "Compacted turn-based history (#%d, kept_messages=%d, evicted=%d)",
            self.compaction_count,
            len(self._history),
            len(evicted),
        )

    def _record_in_history(self, user_text: str | None, assistant_text: str | None) -> None:
        if user_text:
            self._history.append({"role": "user", "content": user_text})
        if assistant_text:
            self._history.append({"role": "assistant", "content": assistant_text})
        if self._should_compact():
            self._compact_history()

    async def driver_turn(self, audio_clip: bytes) -> Turn:
        return await self._driver_turn(Turn(audio_in=bytes(audio_clip)))

    async def text_turn(self, text: str) -> Turn:
        # With text_in already set, the pipeline skips speech-to-text.
        return await self._driver_turn(Turn(source=TurnSource.TEXT, text_in=text))

    async def say(self, text: str) -> Turn:
        """Straight to text-to-speech: no model call, nothing added to the conversation. A model that
        speaks for itself (no TTS) is asked to read the text out instead."""
        tts = self.pipeline.tts
        if tts is None:
            return await self._driver_turn(Turn(source=TurnSource.SAY, text_in=SAY_PROMPT.format(text=text)))
        async with self._turn_lock:
            start = self._clock()
            played = bytearray()
            async for frame in tts.synthesize(one_chunk(text)):
                if frame.pcm_bytes:
                    played.extend(frame.pcm_bytes)
                    self._audio_io.play(frame)
            total_ms = round(elapsed_ms(start, self._clock()), 2)
            return Turn(source=TurnSource.SAY, text_in=text, text_out=text, audio_out=bytes(played) or None,
                        latency_ms={"total_ms": total_ms})

    async def _driver_turn(self, turn: Turn) -> Turn:
        if not self._started:
            raise RuntimeError("TurnBasedBackend must be started before driver_turn")
        async with self._turn_lock:
            now_s = float(self._clock())
            user_prefix = self._drain_pending_context_prefix(now_s)
            messages = self._build_messages()
            cancel_evt = asyncio.Event()
            self._active_cancel_event = cancel_evt
            task = asyncio.create_task(
                self.pipeline.run_turn(
                    turn,
                    messages=messages,
                    tools=self._tools,
                    user_prefix=user_prefix,
                    cancel_event=cancel_evt,
                )
            )
            self._active_task = task
            try:
                completed = await task
            except asyncio.CancelledError:
                turn.cancelled = True
                completed = turn
            finally:
                if self._active_task is task:
                    self._active_task = None
                if self._active_cancel_event is cancel_evt:
                    self._active_cancel_event = None

            self.history.append(completed)
            if not completed.cancelled and (completed.text_in or completed.text_out):
                effective_text_in = completed.text_in
                if (
                    not effective_text_in
                    and self.pipeline.llm.accepts_audio
                    and completed.text_out
                ):
                    effective_text_in = "[driver audio message]"
                user_hist = (
                    f"{user_prefix}\n{effective_text_in}"
                    if (user_prefix and effective_text_in)
                    else (effective_text_in or user_prefix)
                )
                self._record_in_history(user_hist, completed.text_out)
            return completed

    async def event_turn(self, event: EventRecord, *, respond: bool) -> Turn | None:
        if not self._started:
            raise RuntimeError("TurnBasedBackend must be started before event_turn")
        now_s = float(self._clock())
        if not respond:
            self._prune_pending_context(now_s)
            self._pending_context.append((event, now_s))
            max_items = self.config.pending_context_max_items
            if len(self._pending_context) > max_items:
                self._pending_context = self._pending_context[-max_items:]
            return None

        async with self._turn_lock:
            prompt_text = format_proactive_event_prompt(event, self._harness)
            messages = self._build_messages()
            turn = event_turn(event)
            cancel_evt = asyncio.Event()
            self._active_cancel_event = cancel_evt
            task = asyncio.create_task(
                self.pipeline.run_turn(
                    turn,
                    messages=messages,
                    tools=self._tools,
                    user_prompt=prompt_text,
                    cancel_event=cancel_evt,
                )
            )
            self._active_task = task
            try:
                completed = await task
            except asyncio.CancelledError:
                turn.cancelled = True
                completed = turn
            finally:
                if self._active_task is task:
                    self._active_task = None
                if self._active_cancel_event is cancel_evt:
                    self._active_cancel_event = None

            silent_optional = is_silent_optional_turn(completed)
            if silent_optional:
                completed.text_out = None
            self.history.append(completed)
            if not completed.cancelled and not silent_optional and completed.text_out:
                self._record_in_history(completed.text_in, completed.text_out)
            return completed

    async def cancel(self) -> None:
        if self._active_cancel_event is not None:
            self._active_cancel_event.set()
        self._audio_io.flush_output()
        task = self._active_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=0.15)
            except (TimeoutError, asyncio.CancelledError):
                pass

    async def stop(self) -> None:
        self._stopped = True
        self._started = False
        await self.cancel()
        for component in (
            self.pipeline.stt,
            self.pipeline.history_stt,
            self.pipeline.llm,
            self.pipeline.tts,
        ):
            if component is None:
                continue
            aclose = getattr(component, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    logger.debug("Error closing turn-based component %s", type(component).__name__, exc_info=True)
