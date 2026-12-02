"""RaceEngineerAgent orchestrating Harness, AudioIO, PushToTalk, and VoiceBackend."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from racing.app.agent.audio.callouts import CalloutLibrary, callout_clips
from racing.app.agent.audio.io import AudioIO
from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.audio.ptt import PushToTalk
from racing.app.agent.commands import CommandDispatcher
from racing.app.agent.policy import EventAction, EventDecision, EventPolicy
from racing.app.agent.prompt import build_system_prompt
from racing.app.agent.scheduler import TurnScheduler
from racing.app.agent.voice.base import Turn, TurnSource, VoiceBackend
from racing.app.harness import ConversationTurnRecord, EventRecord, Harness
from racing.common.events.catalog import EventType
from racing.common.games import get_game_prompt

logger = logging.getLogger("racing.app.agent.engineer")


def collect_outcome(fut: asyncio.Future[object]) -> None:
    if not fut.cancelled():
        fut.exception()


STATUS_EVERY_S = 0.25
COMMANDS_EVERY_S = 0.1


@dataclass
class _RunIO:
    """What the PTT thread hands the run loop: released clips, always-on audio and barge-in presses."""

    clips: asyncio.Queue[bytes] = field(default_factory=asyncio.Queue)
    audio: asyncio.Queue[bytes] = field(default_factory=asyncio.Queue)
    barge_in: asyncio.Event = field(default_factory=asyncio.Event)
    remove_listener: Callable[[], None] | None = None
    ptt_started_here: bool = False


@dataclass
class _Periodic:
    """Runs a step at most every ``every_s`` seconds of loop time."""

    every_s: float
    due: float = 0.0

    def is_due(self, now: float) -> bool:
        if now < self.due:
            return False
        self.due = now + self.every_s
        return True


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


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
        resolved_clock: Callable[[], float] = clock or harness.now
        self._clock = resolved_clock
        self.policy = policy or EventPolicy(clock=resolved_clock)
        self.commands = CommandDispatcher(self)
        if scheduler is not None:
            self.scheduler = scheduler
            if self.scheduler.on_turn_complete is None:
                self.scheduler.on_turn_complete = self.record_turn
        else:
            self.scheduler = TurnScheduler(
                backend=backend,
                audio_io=audio_io,
                callouts=self.callouts,
                clock=resolved_clock,
                on_turn_complete=self.record_turn,
            )

    @property
    def is_started(self) -> bool:
        """Return True after start() completes and before stop()."""
        return self._started

    def _classify_turn(self, turn: Turn) -> tuple[str, str | None, str | None]:
        if turn.source is TurnSource.CALLOUT:
            return "fixed_callout", "callout", None
        if turn.source is TurnSource.EVENT:
            kind = "proactive_event"
        elif turn.source is TurnSource.TEXT:
            kind = "driver_text"
        elif turn.source is TurnSource.SAY:
            kind = "voice_test"
        elif self.ptt is not None and self.ptt.is_always_on:
            kind = "always_on"
        else:
            kind = "driver"

        provider, model = self.backend.model_identity()
        return kind, provider, model

    def record_turn(self, turn: Turn) -> None:
        ident = id(turn)
        if ident in self._recorded_turn_ids:
            return
        self._recorded_turn_ids.add(ident)
        if (
            turn.optional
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
            event_id=turn.event_id,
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
        self._use_game(self.harness.active_game_id() or self._fallback_game_id)
        self._active_session_id = self.harness.active_session_id()
        self.audio_io.start()
        self.backend.set_turn_callback(self.record_turn)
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
        self.record_turn(turn)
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
        self._record_decision(event, decision)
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
        if event.type == EventType.FLASHBACK:
            self.scheduler.drop_queued_proactive()
        if decision.action == EventAction.SPEAK_FIXED:
            await self.scheduler.submit_fixed_callout(event)
        elif decision.action == EventAction.INJECT_AND_RESPOND:
            await self.scheduler.submit_proactive_turn(event)
        elif decision.action == EventAction.INJECT_SILENT:
            await self.backend.event_turn(event, respond=False)
        return decision

    def _record_decision(self, event: EventRecord, decision: EventDecision) -> None:
        try:
            self.harness.record_decision(event, decision.action.value, decision.reason)
        except Exception:
            logger.exception("Failed to record the decision for event %s", event.type)

    def status(self) -> dict[str, Any]:
        """What the agent is doing now, for the GUI's engineer view."""
        provider, model = self.backend.model_identity()
        active = self.scheduler.active_item
        ptt = self.ptt
        return {
            "pid": os.getpid(),
            "running": self._started and not self._stop_requested,
            "backend": type(self.backend).__name__,
            "provider": provider,
            "model": model,
            "game_id": self._active_game_id,
            "session_id": self._active_session_id,
            "speaking": None if active is None else {
                "kind": active.kind.value, "event_type": active.event.type if active.event is not None else None,
            },
            "queued": self.scheduler.queued_count,
            "ptt": None if ptt is None else {
                "source": ptt.config.source,
                "held": self.scheduler.ptt_held,
                "recording": ptt.is_recording,
                "level_dbfs": _rounded(ptt.level_dbfs),
                "ambient_dbfs": _rounded(ptt.ambient_dbfs),
                "min_rms_dbfs": ptt.config.min_rms_dbfs,
                "max_gate_dbfs": ptt.config.max_gate_dbfs,
            },
            "policy": {
                "decisions": self.policy.decisions_count,
                "dropped_expired": self.policy.dropped_expired,
                "dropped_duplicate": self.policy.dropped_duplicate,
                "dropped_throttled": self.policy.dropped_throttled,
            },
            "turns": len(self.completed_turns),
            "callout_clips": callout_clips(self.policy.fixed_callout_types),
        }

    def _publish_status(self) -> None:
        try:
            self.harness.publish_status(self.status())
        except Exception:
            logger.exception("Failed to publish the agent status")

    async def sync_session(self) -> None:
        """Follow the active session; ``run()`` calls this every tick.

        Starts a fresh conversation when the active session changes (e.g. a restarted race).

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
        self._use_game(self.harness.active_game_id() or self._fallback_game_id)
        self.policy.reset()
        tools = self.harness.list_tools(provider=self.backend.provider_schema)
        logger.info(
            "New session %s (was %s, game=%s); resetting the conversation",
            session_id,
            previous,
            self._active_game_id,
        )
        await self.backend.reset_session(tools, self.system_prompt)

    def _use_game(self, game_id: str | None) -> bool:
        """Switch the system prompt to ``game_id``'s; True when it changed.

        An explicitly given system prompt is never replaced.
        """
        if self._explicit_system_prompt or game_id == self._active_game_id:
            return False
        self._active_game_id = game_id
        self.system_prompt = build_system_prompt(game_id=game_id)
        return True

    async def _sync_game_prompt(self) -> None:
        detected = self.harness.active_game_id()
        if not detected or not self._use_game(detected):
            return
        self.backend.set_system_prompt(self.system_prompt)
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
        self._publish_status()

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
        io = self._attach_ptt(loop)
        deadline = (loop.time() + duration_s) if duration_s is not None else None
        commands = _Periodic(COMMANDS_EVERY_S, due=loop.time())
        status = _Periodic(STATUS_EVERY_S, due=loop.time())
        self._log_loop_start(poll_interval_s, duration_s)
        try:
            while not self._stop_requested:
                await self._tick(io)
                if commands.is_due(loop.time()):
                    await self.commands.poll()
                if status.is_due(loop.time()):
                    self._publish_status()
                if deadline is not None and loop.time() >= deadline:
                    logger.info("RaceEngineerAgent duration_s=%.1fs elapsed; exiting loop.", duration_s)
                    break
                await asyncio.sleep(poll_interval_s)
        finally:
            self._detach_ptt(io)

    def _attach_ptt(self, loop: asyncio.AbstractEventLoop) -> _RunIO:
        """Route the PTT thread's callbacks into the loop's queues, starting PTT if needed."""
        io = _RunIO()
        if self.ptt is None:
            return io
        if self.ptt.is_always_on:
            io.remove_listener = self.ptt.add_listener(
                on_audio=lambda chunk: loop.call_soon_threadsafe(io.audio.put_nowait, chunk)
            )
        else:
            io.remove_listener = self.ptt.add_listener(
                on_press=lambda _src: loop.call_soon_threadsafe(io.barge_in.set),
                on_release=lambda clip: loop.call_soon_threadsafe(io.clips.put_nowait, clip.pcm_bytes),
            )
        if not self.ptt.is_running:
            self.ptt.start()
            io.ptt_started_here = True
        return io

    def _detach_ptt(self, io: _RunIO) -> None:
        if self.ptt is None:
            return
        if io.ptt_started_here:
            self.ptt.stop()
        if io.remove_listener is not None:
            io.remove_listener()

    def _log_loop_start(self, poll_interval_s: float, duration_s: float | None) -> None:
        logger.info(
            "RaceEngineerAgent loop started (poll_interval=%.3fs, duration=%s, ptt=%s)",
            poll_interval_s,
            f"{duration_s:.1f}s" if duration_s is not None else "unlimited",
            "none" if self.ptt is None else ("always-on" if self.ptt.is_always_on else self.ptt.config.source),
        )

    async def _tick(self, io: _RunIO) -> None:
        """One pass of the loop: session, events, PTT input, then an idle resync."""
        await self.sync_session()
        for event in self.harness.poll_events():
            await self.handle_event(event)
        await self._handle_barge_in(io)
        await self._forward_always_on_audio(io)
        await self._submit_ptt_clips(io)
        await self._release_if_ptt_up()
        await self._maybe_idle_resync()

    async def _handle_barge_in(self, io: _RunIO) -> None:
        """A PTT press interrupts the engineer and drops clips not yet submitted."""
        if not io.barge_in.is_set():
            return
        io.barge_in.clear()
        dropped_clips = 0
        while not io.clips.empty():
            io.clips.get_nowait()
            dropped_clips += 1
        logger.debug("Agent handling PTT barge-in press (discarded_clips=%d)", dropped_clips)
        await self.scheduler.on_ptt_press()
        if self._prewarm_task is None or self._prewarm_task.done():
            self._prewarm_task = asyncio.create_task(self.backend.prewarm())

    async def _forward_always_on_audio(self, io: _RunIO) -> None:
        while not io.audio.empty():
            chunk = io.audio.get_nowait()
            sample_rate = self.ptt.fmt.sample_rate_hz if self.ptt is not None else 16000
            logger.debug("Forwarding always-on audio chunk (%d bytes, %dHz)", len(chunk), sample_rate)
            await self.on_audio_chunk(chunk, sample_rate_hz=sample_rate)

    async def _submit_ptt_clips(self, io: _RunIO) -> None:
        while not io.clips.empty():
            clip_bytes = io.clips.get_nowait()
            if self.ptt is not None and not self.ptt.is_always_on and self.ptt.is_recording:
                logger.debug("Discarding stale PTT clip (%d bytes) while still recording", len(clip_bytes))
                continue
            if self.scheduler.ptt_held:
                await self.scheduler.on_ptt_release()
            logger.debug("Submitting PTT clip (%d bytes) to scheduler", len(clip_bytes))
            fut = await self.scheduler.submit_driver_turn(clip_bytes)
            # Nobody awaits this turn: collect its outcome so a failure (already logged by the
            # scheduler) is not reported again as "Future exception was never retrieved".
            fut.add_done_callback(collect_outcome)

    async def _release_if_ptt_up(self) -> None:
        """Catch a release whose clip was discarded (too short or silent): the scheduler still holds PTT."""
        if (
            self.ptt is not None
            and not self.ptt.is_always_on
            and self.scheduler.ptt_held
            and not self.ptt.is_recording
        ):
            await self.scheduler.on_ptt_release()

    async def _maybe_idle_resync(self) -> None:
        if self.scheduler.active_item is None and not self.scheduler.ptt_held and self.scheduler.queued_count == 0:
            await self.backend.maybe_resync()

    async def __aenter__(self) -> RaceEngineerAgent:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()
