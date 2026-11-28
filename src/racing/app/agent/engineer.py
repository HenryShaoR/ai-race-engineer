"""RaceEngineerAgent orchestrating Harness, AudioIO, PushToTalk, and VoiceBackend."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

from racing.app.agent.audio.callouts import CalloutLibrary
from racing.app.agent.audio.io import AudioIO
from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.audio.ptt import CapturedClip, PushToTalk
from racing.app.agent.policy import EventAction, EventDecision, EventPolicy
from racing.app.agent.prompt import build_system_prompt
from racing.app.agent.scheduler import TurnScheduler
from racing.app.agent.voice.base import Turn, VoiceBackend
from racing.app.agent.voice.events import OPTIONAL_EVENT_PREFIXES
from racing.app.harness import Harness
from racing.common.canonical import ConversationTurnRecord, EventRecord
from racing.common.games import get_game_prompt

logger = logging.getLogger("racing.app.agent.engineer")


class RaceEngineerAgent:
    """Coordinates push-to-talk clips, harness events, audio I/O, TurnScheduler, and VoiceBackend."""

    def __init__(
        self,
        *,
        harness: Harness,
        backend: VoiceBackend,
        audio_io: AudioIO,
        ptt: PushToTalk | None = None,
        callouts: CalloutLibrary | None = None,
        scheduler: TurnScheduler | None = None,
        policy: EventPolicy | None = None,
        system_prompt: str | None = None,
        game_id: str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.harness = harness
        self.backend = backend
        self.audio_io = audio_io
        self.ptt = ptt
        self.callouts = callouts or CalloutLibrary()
        self._explicit_system_prompt = system_prompt is not None
        self._fallback_game_id = game_id
        self._active_game_id = self.harness.active_game_id() or game_id
        self._active_session_id: int | None = None
        self.system_prompt = (
            system_prompt
            if system_prompt is not None
            else build_system_prompt(game_id=self._active_game_id)
        )
        self.completed_turns: list[Turn] = []
        self._started = False
        self._stop_requested = False
        self._recorded_turn_ids: set[int] = set()
        self._prewarm_task: asyncio.Task[None] | None = None
        resolved_clock: Callable[[], float] = clock or getattr(harness, "_clock", None) or time.time
        self._clock = resolved_clock
        self.policy = policy or EventPolicy(clock=resolved_clock)
        if scheduler is not None:
            self.scheduler = scheduler
            if self.scheduler._on_turn_complete is None:
                self.scheduler._on_turn_complete = self._record_turn
        else:
            self.scheduler = TurnScheduler(
                backend=backend,
                audio_io=audio_io,
                callouts=self.callouts,
                clock=resolved_clock,
                on_turn_complete=self._record_turn,
            )

    @property
    def is_started(self) -> bool:
        """Return True after start() completes and before stop()."""
        return self._started

    def _classify_turn(self, turn: Turn) -> tuple[str, str | None, str | None]:
        text_in = turn.text_in or ""
        if text_in.startswith("[callout:"):
            return "fixed_callout", "callout", None
        if text_in.startswith("[event:"):
            kind = "proactive_event"
        elif self.ptt is not None and self.ptt.is_always_on:
            kind = "always_on"
        else:
            kind = "driver"

        cfg = getattr(self.backend, "config", None)
        if cfg is not None and hasattr(cfg, "provider") and hasattr(cfg, "model"):
            return kind, str(cfg.provider), str(cfg.model)
        llm_cfg = getattr(cfg, "llm", None) if cfg is not None else None
        if llm_cfg is not None and hasattr(llm_cfg, "provider") and hasattr(llm_cfg, "model"):
            return kind, str(llm_cfg.provider), str(llm_cfg.model)
        provider = getattr(self.backend, "provider_schema", None) or type(self.backend).__name__
        return kind, str(provider), None

    def _record_turn(self, turn: Turn) -> None:
        ident = id(turn)
        if ident in self._recorded_turn_ids:
            return
        self._recorded_turn_ids.add(ident)
        if (
            (turn.text_in or "").startswith(OPTIONAL_EVENT_PREFIXES)
            and not turn.audio_out
            and not turn.text_out
            and not turn.tool_calls
        ):
            logger.debug("Skipping persistence for silent optional %s turn", turn.text_in)
            return
        self.completed_turns.append(turn)

        turn_kind, provider, model = self._classify_turn(turn)
        record = ConversationTurnRecord(
            id=None,
            session_id=None,
            created_at=float(self._clock()),
            lap=None,
            turn_kind=turn_kind,
            provider=provider,
            model=model,
            text_in=turn.text_in,
            text_out=turn.text_out,
            tool_calls=list(turn.tool_calls),
            cancelled=bool(turn.cancelled),
            latency_ms=dict(turn.latency_ms),
        )
        try:
            self.harness.record_conversation_turn(record)
        except Exception:
            logger.exception("Failed to persist conversation turn")

    async def start(self) -> None:
        """Open AudioIO and initialize VoiceBackend and TurnScheduler."""
        if self._started:
            return
        self._stop_requested = False
        if not self._explicit_system_prompt:
            resolved_game = self.harness.active_game_id() or self._fallback_game_id
            if resolved_game != self._active_game_id:
                self._active_game_id = resolved_game
                self.system_prompt = build_system_prompt(game_id=resolved_game)
        self._active_session_id = self.harness.active_session_id()
        self.audio_io.start()
        self.backend.set_turn_callback(self._record_turn)
        tools = self.harness.list_tools(provider=self.backend.provider_schema)
        logger.info(
            "Starting RaceEngineerAgent (backend=%s, schema=%s, game=%s, tools=%d)",
            type(self.backend).__name__,
            self.backend.provider_schema,
            self._active_game_id,
            len(tools),
        )
        await self.backend.start(tools, self.system_prompt)
        await self.scheduler.start()
        self._started = True
        logger.info("RaceEngineerAgent started cleanly.")

    async def on_audio_chunk(self, pcm_chunk: bytes, *, sample_rate_hz: int = 16000) -> None:
        """Forward live microphone PCM chunks to VoiceBackend when PTT gating is disabled."""
        if not self._started:
            await self.start()
        await self.backend.stream_audio(pcm_chunk, sample_rate_hz=sample_rate_hz)

    async def on_driver_clip(self, audio: bytes) -> Turn:
        """Schedule and await one driver push-to-talk turn through TurnScheduler."""
        if not self._started:
            await self.start()
        fut = await self.scheduler.submit_driver_turn(audio)
        turn = await fut
        if turn is None:
            return Turn(audio_in=bytes(audio), cancelled=True)
        self._record_turn(turn)
        return turn

    async def on_fixed_callout(
        self,
        event: EventRecord,
        *,
        clip: AudioFrame | None = None,
    ) -> Turn | None:
        """Schedule a fixed-audio event callout through TurnScheduler."""
        if not self._started:
            await self.start()
        fut = await self.scheduler.submit_fixed_callout(event, clip=clip)
        return await fut

    async def on_event(self, event: EventRecord, *, respond: bool = False) -> Turn | None:
        """Forward a telemetry event silently or schedule a proactive LLM response turn."""
        if not self._started:
            await self.start()
        if not respond:
            return await self.backend.event_turn(event, respond=False)
        fut = await self.scheduler.submit_proactive_turn(event)
        return await fut

    async def handle_event(self, event: EventRecord) -> EventDecision:
        """Evaluate an event via EventPolicy and dispatch callouts/LLM turns without blocking."""
        if not self._started:
            await self.start()
        decision = self.policy.decide(event)
        if decision.action == EventAction.DROP:
            logger.debug(
                "Event [%s] (lap=%s, critical=%s) -> drop (%s)",
                event.type,
                event.lap,
                event.critical,
                decision.reason,
            )
            return decision

        logger.info(
            "Event [%s] (lap=%s, critical=%s) -> %s (%s): %s",
            event.type,
            event.lap,
            event.critical,
            decision.action.value,
            decision.reason,
            event.payload,
        )
        if event.type == "flashback":
            self.scheduler.drop_queued_proactive()
        if decision.action == EventAction.SPEAK_FIXED:
            if decision.also_inject_context:
                await self.backend.event_turn(event, respond=False)
            await self.scheduler.submit_fixed_callout(event)
        elif decision.action == EventAction.INJECT_AND_RESPOND:
            await self.scheduler.submit_proactive_turn(event)
        elif decision.action == EventAction.INJECT_SILENT:
            await self.backend.event_turn(event, respond=False)
        return decision

    async def _sync_session(self) -> None:
        """Start a fresh conversation when the active session changes (e.g. a restarted race).

        The previous session's conversation, buffered events and callout state describe a
        race that no longer exists, so the backend is reset with the new session's tools and
        prompt. The first session seen after startup only updates the game prompt.
        """
        session_id = self.harness.active_session_id()
        previous = self._active_session_id
        if session_id is None or session_id == previous:
            await self._sync_game_prompt()
            return
        self._active_session_id = session_id
        if previous is None:
            await self._sync_game_prompt()
            return
        if not self._explicit_system_prompt:
            game = self.harness.active_game_id() or self._fallback_game_id
            self._active_game_id = game
            self.system_prompt = build_system_prompt(game_id=game)
        self.policy.reset()
        tools = self.harness.list_tools(provider=self.backend.provider_schema)
        logger.info(
            "New session %s (was %s, game=%s); resetting the conversation",
            session_id,
            previous,
            self._active_game_id,
        )
        await self.backend.reset_session(tools, self.system_prompt)

    async def _sync_game_prompt(self) -> None:
        if self._explicit_system_prompt:
            return
        detected = self.harness.active_game_id()
        if not detected or detected == self._active_game_id:
            return
        self._active_game_id = detected
        self.system_prompt = build_system_prompt(game_id=detected)
        if hasattr(self.backend, "_system_prompt"):
            self.backend._system_prompt = self.system_prompt
        game_prompt = get_game_prompt(detected)
        logger.info("Detected active game '%s'; updated agent game prompt", detected)
        if self._started and game_prompt:
            await self.backend.event_turn(
                EventRecord(
                    id=None,
                    session_id=0,
                    type="game_detected",
                    priority=3,
                    lap=None,
                    created_at=float(self._clock()),
                    payload={"game_id": detected, "instructions": game_prompt},
                ),
                respond=False,
            )

    async def cancel_current(self) -> None:
        """Cancel any in-flight backend/callout speech and flush queued audio output."""
        await self.scheduler.cancel_current()

    async def stop(self) -> None:
        """Stop the agent loop, PTT listener, scheduler, backend session, and audio streams."""
        logger.info(
            "Stopping RaceEngineerAgent (completed_turns=%d, dropped_expired=%d, dropped_dup=%d, dropped_throttled=%d)",
            len(self.completed_turns),
            self.policy.dropped_expired,
            self.policy.dropped_duplicate,
            self.policy.dropped_throttled,
        )
        self._stop_requested = True
        if self._prewarm_task is not None and not self._prewarm_task.done():
            self._prewarm_task.cancel()
            try:
                await self._prewarm_task
            except asyncio.CancelledError:
                pass
        self._prewarm_task = None
        if self.ptt is not None:
            self.ptt.stop()
        await self.scheduler.stop()
        if self._started:
            await self.backend.stop()
        self.audio_io.stop()
        self._started = False

    async def run(
        self,
        *,
        duration_s: float | None = None,
        poll_interval_s: float = 0.02,
    ) -> None:
        """Run the offline/live event + push-to-talk loop until stopped or duration expires."""
        if not self._started:
            await self.start()

        loop = asyncio.get_running_loop()
        clip_queue: asyncio.Queue[bytes] = asyncio.Queue()
        audio_queue: asyncio.Queue[bytes] = asyncio.Queue()
        barge_in_event = asyncio.Event()
        prev_on_press: Any = None
        prev_on_release: Any = None
        prev_on_audio: Any = None
        ptt_started_here = False

        if self.ptt is not None:
            prev_on_press = self.ptt._on_press
            prev_on_release = self.ptt._on_release
            prev_on_audio = self.ptt._on_audio

            if self.ptt.is_always_on:
                def _on_audio(chunk: bytes) -> None:
                    if prev_on_audio is not None:
                        prev_on_audio(chunk)
                    loop.call_soon_threadsafe(audio_queue.put_nowait, chunk)

                self.ptt._on_audio = _on_audio
            else:
                def _on_press(src: str) -> None:
                    if prev_on_press is not None:
                        prev_on_press(src)
                    loop.call_soon_threadsafe(barge_in_event.set)

                def _on_clip(clip: CapturedClip) -> None:
                    if prev_on_release is not None:
                        prev_on_release(clip)
                    loop.call_soon_threadsafe(clip_queue.put_nowait, clip.pcm_bytes)

                self.ptt._on_press = _on_press
                self.ptt._on_release = _on_clip

            if self.ptt._thread is None:
                self.ptt.start()
                ptt_started_here = True

        deadline = (loop.time() + duration_s) if duration_s is not None else None
        logger.info(
            "RaceEngineerAgent loop started (poll_interval=%.3fs, duration=%s, ptt=%s)",
            poll_interval_s,
            f"{duration_s:.1f}s" if duration_s is not None else "unlimited",
            "none" if self.ptt is None else ("always-on" if self.ptt.is_always_on else self.ptt.config.source),
        )
        try:
            while not self._stop_requested:
                await self._sync_session()
                for event in self.harness.poll_events():
                    await self.handle_event(event)

                if barge_in_event.is_set():
                    barge_in_event.clear()
                    dropped_clips = 0
                    while not clip_queue.empty():
                        clip_queue.get_nowait()
                        dropped_clips += 1
                    logger.debug("Agent handling PTT barge-in press (discarded_clips=%d)", dropped_clips)
                    await self.scheduler.on_ptt_press()
                    prewarm = getattr(self.backend, "prewarm_connection", None)
                    if callable(prewarm) and (self._prewarm_task is None or self._prewarm_task.done()):
                        self._prewarm_task = asyncio.create_task(prewarm())

                while not audio_queue.empty():
                    chunk = audio_queue.get_nowait()
                    sample_rate = self.ptt.fmt.sample_rate_hz if self.ptt is not None else 16000
                    logger.debug("Forwarding always-on audio chunk (%d bytes, %dHz)", len(chunk), sample_rate)
                    await self.on_audio_chunk(chunk, sample_rate_hz=sample_rate)

                while not clip_queue.empty():
                    clip_bytes = clip_queue.get_nowait()
                    if self.ptt is not None and not self.ptt.is_always_on and self.ptt.is_recording:
                        logger.debug("Discarding stale PTT clip (%d bytes) while still recording", len(clip_bytes))
                        continue
                    if self.scheduler.ptt_held:
                        await self.scheduler.on_ptt_release()
                    logger.debug("Submitting PTT clip (%d bytes) to scheduler", len(clip_bytes))
                    await self.scheduler.submit_driver_turn(clip_bytes)

                if (
                    self.ptt is not None
                    and not self.ptt.is_always_on
                    and self.scheduler.ptt_held
                    and not self.ptt.is_recording
                ):
                    await self.scheduler.on_ptt_release()

                maybe_resync = getattr(self.backend, "maybe_resync", None)
                if (
                    callable(maybe_resync)
                    and self.scheduler.active_item is None
                    and not self.scheduler.ptt_held
                    and self.scheduler.queued_count == 0
                ):
                    await maybe_resync()

                if deadline is not None and loop.time() >= deadline:
                    logger.info("RaceEngineerAgent duration_s=%.1fs elapsed; exiting loop.", duration_s)
                    break
                await asyncio.sleep(poll_interval_s)
        finally:
            if self.ptt is not None:
                if ptt_started_here:
                    self.ptt.stop()
                self.ptt._on_press = prev_on_press
                self.ptt._on_release = prev_on_release
                self.ptt._on_audio = prev_on_audio

    async def __aenter__(self) -> RaceEngineerAgent:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()
