"""Shared RealtimeBackend lifecycle, PTT/always-on routing, tool calls, latency, and session resync."""

from __future__ import annotations

import asyncio
import logging
import time
from abc import abstractmethod
from collections.abc import Callable, Mapping
from typing import Any

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.voice.base import SAY_PROMPT, Turn, TurnSource, VoiceBackend
from racing.app.agent.voice.events import (
    build_race_context_snapshot,
    event_turn_tag,
    format_proactive_event_prompt,
    format_silent_event_text,
    is_optional_event,
    to_llm_json,
)
from racing.app.agent.voice.realtime.transport import (
    AiohttpWebSocketTransport,
    TransportFactory,
    WebSocketTransport,
)
from racing.app.agent.voice.realtime.turns import RealtimeTurns
from racing.app.harness import EventRecord, Harness
from racing.common.config import RealtimeConfig

logger = logging.getLogger("racing.app.agent.voice.realtime")

class RealtimeBackend(VoiceBackend):
    """Abstract base for realtime speech-to-speech WebSocket backends (PTT and no-PTT modes)."""

    input_sample_rate_hz: int = 16000
    output_sample_rate_hz: int = 24000

    def __init__(
        self,
        config: RealtimeConfig,
        harness: Harness,
        audio_io: AudioIO,
        *,
        api_key: str | None = None,
        ptt_enabled: bool = True,
        transport_factory: TransportFactory | None = None,
        clock: Callable[[], float] = time.monotonic,
        setup_timeout_s: float = 10.0,
    ) -> None:
        self.config = config
        self._api_key = api_key
        self._harness = harness
        self._audio_io = audio_io
        self._ptt_enabled = bool(ptt_enabled)
        self._transport_factory: TransportFactory = (
            transport_factory or AiohttpWebSocketTransport
        )
        self._clock = clock
        self._setup_timeout_s = float(setup_timeout_s)

        self._tools: list[dict[str, Any]] = []
        self._system_prompt: str = ""
        self._transport: WebSocketTransport | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._setup_evt: asyncio.Event | None = None
        self._setup_error: BaseException | None = None
        self._setup_completed: bool = False
        self._session_started_at: float = 0.0
        self._resync_needed: bool = False
        self._new_race_session: bool = False
        self._idle_disconnected: bool = False
        self._resync_count: int = 0
        self._next_reconnect_at: float = 0.0
        self._reconnect_backoff_s: float = 1.0
        self._stopped: bool = False
        self._started: bool = False

        self._connect_lock = asyncio.Lock()
        self._turn_lock = asyncio.Lock()
        self.turns = RealtimeTurns(
            harness=harness,
            audio_io=audio_io,
            clock=clock,
            ptt_enabled=self._ptt_enabled,
            output_sample_rate_hz=self.output_sample_rate_hz,
        )

    @property
    def history(self) -> list[Turn]:
        return self.turns.history

    @property
    def api_key(self) -> str | None:
        return self._api_key

    @property
    def is_started(self) -> bool:
        """Return True after start() completes and before stop()."""
        return self._started

    @property
    def ptt_enabled(self) -> bool:
        """Return True for push-to-talk (manual boundaries), False for server-VAD always-on."""
        return self._ptt_enabled

    @property
    def resync_count(self) -> int:
        """Number of times resync_session() re-established the realtime session."""
        return self._resync_count

    @property
    def session_age_s(self) -> float:
        """Seconds elapsed since the active WebSocket session opened."""
        if not self._started or self._session_started_at <= 0.0:
            return 0.0
        return max(0.0, self._clock() - self._session_started_at)

    @property
    def last_latency_ms(self) -> dict[str, float]:
        """Latency metrics dict from the most recently completed turn."""
        if not self.history:
            return {}
        return dict(self.history[-1].latency_ms)

    def set_turn_callback(self, callback: Callable[[Turn], None] | None) -> None:
        """Register callback invoked when an always-on server-VAD turn completes."""
        self.turns.on_turn_complete = callback

    @abstractmethod
    def _build_ws_url_and_headers(self) -> tuple[str, dict[str, str]]:
        """Return WebSocket URL and HTTP headers for opening a session."""

    @abstractmethod
    async def _send_session_setup(self) -> None:
        """Transmit provider setup / session.update message."""

    @abstractmethod
    async def _send_audio_chunk(self, pcm_bytes: bytes, sample_rate_hz: int) -> None:
        """Transmit one chunk of PCM audio encoded in provider input format."""

    @abstractmethod
    async def _send_turn_start(self) -> None:
        """Transmit manual start-of-turn signal (used when ptt_enabled=True)."""

    @abstractmethod
    async def _send_turn_end(self) -> None:
        """Transmit manual end-of-turn / response trigger (used when ptt_enabled=True)."""

    @abstractmethod
    async def _inject_context_text(self, text: str, *, respond: bool) -> None:
        """Inject text context into session history, optionally requesting a reply."""

    @abstractmethod
    async def _send_cancel(self) -> None:
        """Notify provider to interrupt/cancel the current response if supported."""

    @abstractmethod
    async def _handle_server_message(self, msg: dict[str, Any]) -> None:
        """Process one decoded JSON message received from the provider WebSocket."""

    async def _send_json(self, payload: Mapping[str, Any]) -> None:
        if self._transport is None or not self._transport.connected:
            raise RuntimeError("Realtime WebSocket transport is not connected")
        await self._transport.send_json(payload)

    def _mark_setup_complete(self, error: BaseException | None = None) -> None:
        if error is not None:
            if self._setup_error is None:
                self._setup_error = error
        else:
            self._setup_completed = True
        if self._setup_evt is not None:
            self._setup_evt.set()

    def _mark_resync_needed(self) -> None:
        self._resync_needed = True

    @staticmethod
    def _is_inactivity_close(exc: BaseException) -> bool:
        return "inactivity" in str(exc).lower()

    async def _receive_loop(self, transport: WebSocketTransport) -> None:
        try:
            while not self._stopped and transport.connected:
                msg = await transport.receive_json()
                if msg is None:
                    if self._setup_completed and not self._stopped:
                        logger.info("Realtime WebSocket closed by peer while active; marking for reconnect")
                        if self._ptt_enabled:
                            self._idle_disconnected = True
                        else:
                            self._resync_needed = True
                    break
                await self._handle_server_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._setup_completed and not self._stopped:
                if self._ptt_enabled and self._is_inactivity_close(exc):
                    logger.info(
                        "Realtime session closed due to client inactivity; will reconnect automatically on next turn"
                    )
                    self._idle_disconnected = True
                else:
                    logger.warning("Realtime WebSocket disconnected (%s); marking session for reconnect", exc)
                    self._resync_needed = True
                self.turns.abandon(error=exc)
            else:
                logger.exception("Realtime receive loop failed")
                self._mark_setup_complete(error=exc)
                self.turns.abandon(error=exc, record=False)
        finally:
            logger.debug("Realtime receive loop exited")
            if not self._setup_completed and self._setup_error is None:
                self._mark_setup_complete(
                    error=RuntimeError("Realtime WebSocket closed before session setup completed")
                )
            elif self._setup_evt is not None and not self._setup_evt.is_set():
                self._setup_evt.set()
            self.turns.abandon()

    async def _close_transport(self) -> None:
        recv = self._recv_task
        self._recv_task = None
        if recv is not None and not recv.done():
            recv.cancel()
            try:
                await recv
            except asyncio.CancelledError:
                pass
        if self._transport is not None:
            await self._transport.close()
            self._transport = None

    async def _open_session(self) -> None:
        url, headers = self._build_ws_url_and_headers()
        logger.info(
            "Opening realtime session (provider=%s, model=%s, ptt=%s, voice=%s, tools=%d)",
            self.config.provider,
            self.config.model,
            self._ptt_enabled,
            self.config.voice,
            len(self._tools),
        )
        transport = self._transport_factory()
        self._setup_error = None
        self._setup_completed = False
        self._setup_evt = asyncio.Event()
        await transport.connect(url, headers=headers)
        self._transport = transport
        self._session_started_at = self._clock()
        self._resync_needed = False
        self.turns.reset_followup()
        self._recv_task = asyncio.create_task(self._receive_loop(transport))
        try:
            await self._send_session_setup()
            await asyncio.wait_for(self._setup_evt.wait(), timeout=self._setup_timeout_s)
            if self._setup_error is not None:
                raise self._setup_error
            self._idle_disconnected = False
            self._resync_needed = False
            self._next_reconnect_at = 0.0
            self._reconnect_backoff_s = 1.0
            logger.info("Realtime session ready (provider=%s, model=%s)", self.config.provider, self.config.model)
        except Exception:
            logger.exception("Realtime session setup failed/timed out")
            await self._close_transport()
            raise

    def _build_resync_summary(self) -> str:
        """Build compact session resync context strictly through Harness.call()."""
        if self._new_race_session:
            payload = {"new_session": True, **build_race_context_snapshot(self._harness)}
            return (
                "A new session has started (for example a restarted race); anything said "
                "before is about the previous session. Silent race state context "
                "(do not speak until asked): "
                + to_llm_json(payload)
            )
        payload = {"session_resync": True, **build_race_context_snapshot(self._harness)}
        return (
            "Session reconnected cleanly. Silent race state context for continuity "
            "(do not speak until asked): "
            + to_llm_json(payload)
        )

    async def reset_session(self, tools: list[dict[str, Any]], system_prompt: str) -> None:
        """Reconnect at the next idle moment so the new session starts with an empty conversation."""
        self._tools = list(tools)
        self._system_prompt = system_prompt
        self._new_race_session = True
        self._resync_needed = True
        logger.info("Realtime conversation will reset for a new session")

    def _needs_reconnect(self) -> bool:
        return (
            self._transport is None
            or not self._transport.connected
            or self._idle_disconnected
            or self._resync_needed
            or self.session_age_s >= self.config.session_max_age_s
        )

    async def resync_session(self, *, force: bool = True) -> None:
        """Close the aging/disconnected WebSocket session, open a fresh one, and inject compact race context."""
        async with self._connect_lock:
            if not force and not self._needs_reconnect():
                return
            logger.info(
                "Resyncing realtime session (age=%.1fs, go_away=%s, idle_disconnected=%s, resync_count=%d)",
                self.session_age_s,
                self._resync_needed,
                self._idle_disconnected,
                self._resync_count,
            )
            try:
                await self._close_transport()
                await self._open_session()
                summary = self._build_resync_summary()
                self._new_race_session = False
                await self._inject_context_text(summary, respond=False)
                self._resync_count += 1
                logger.info("Realtime session resynced cleanly (#%d)", self._resync_count)
            except Exception:
                self._next_reconnect_at = self._clock() + self._reconnect_backoff_s
                self._reconnect_backoff_s = min(self._reconnect_backoff_s * 2.0, 10.0)
                raise

    async def _maybe_resync(self) -> None:
        if not self._started or self.turns.active is not None:
            return
        if self._needs_reconnect():
            await self.resync_session(force=False)

    async def maybe_resync(self) -> bool:
        """Resync the session if aging/goAway-flagged while idle; return True if resynced."""
        if not self._started or self.turns.active is not None:
            return False
        if self._idle_disconnected and self._ptt_enabled:
            return False
        if self._needs_reconnect():
            if self._clock() < self._next_reconnect_at:
                return False
            try:
                await self.resync_session(force=False)
                return True
            except Exception as exc:
                logger.warning("Idle session reconnect failed (backoff %.1fs): %s", self._reconnect_backoff_s, exc)
                return False
        return False

    def set_system_prompt(self, system_prompt: str) -> None:
        self._system_prompt = system_prompt

    def model_identity(self) -> tuple[str, str | None]:
        return self.config.provider, self.config.model

    async def prewarm(self) -> None:
        """Reconnect in the background on PTT press if the idle session was closed by the peer."""
        if not self._started or not self._needs_reconnect():
            return
        try:
            await self.resync_session(force=False)
        except Exception as exc:
            logger.warning("Pre-warm reconnect failed; will retry on turn submit: %s", exc)

    def _prepare_input_pcm(self, pcm_bytes: bytes, src_rate_hz: int) -> bytes:
        if not pcm_bytes or src_rate_hz == self.input_sample_rate_hz:
            return pcm_bytes
        return self._audio_io.resample(pcm_bytes, src_rate_hz, self.input_sample_rate_hz)

    async def start(self, tools: list[dict[str, Any]], system_prompt: str) -> None:
        self._tools = list(tools)
        self._system_prompt = system_prompt
        self._stopped = False
        await self._open_session()
        self._started = True

    async def stream_audio(self, pcm_chunk: bytes, *, sample_rate_hz: int = 16000) -> None:
        """Continuously stream mic chunks upstream when running without PTT gating."""
        if not pcm_chunk:
            return
        if not self._started:
            raise RuntimeError("RealtimeBackend must be started before streaming audio")
        await self._maybe_resync()
        resampled = self._prepare_input_pcm(pcm_chunk, sample_rate_hz)
        await self._send_audio_chunk(resampled, self.input_sample_rate_hz)

    async def driver_turn(self, audio_clip: bytes) -> Turn:
        """Send one driver utterance clip (PTT or direct) and await completion of the response turn."""
        if not self._started:
            raise RuntimeError("RealtimeBackend must be started before driver_turn")
        async with self._turn_lock:
            await self._maybe_resync()
            logger.debug("Starting driver_turn (%d bytes PCM)", len(audio_clip))
            turn_future = self.turns.begin(accepting=False, audio_in=bytes(audio_clip))

            if self._ptt_enabled:
                await self._send_turn_start()

            src_rate = self._audio_io.input_format.sample_rate_hz
            prepared = self._prepare_input_pcm(audio_clip, src_rate)
            chunk_bytes = max(320, int(self.input_sample_rate_hz * 0.04) * 2)
            for offset in range(0, len(prepared), chunk_bytes):
                await self._send_audio_chunk(
                    prepared[offset : offset + chunk_bytes],
                    self.input_sample_rate_hz,
                )

            # Reset start timestamp right at turn end so latency measures response generation wait
            if self.turns.active is not None:
                self.turns.active.started_at = self._clock()
            self.turns.accepting_response = True
            if self._ptt_enabled:
                await self._send_turn_end()

            return await turn_future

    async def text_turn(self, text: str) -> Turn:
        """Send a typed driver message as a user message and await the spoken answer."""
        if not self._started:
            raise RuntimeError("RealtimeBackend must be started before text_turn")
        async with self._turn_lock:
            await self._maybe_resync()
            turn_future = self.turns.begin(accepting=True, source=TurnSource.TEXT)
            self.turns.active.text_in_parts.append(text)
            await self._inject_context_text(text, respond=True)
            return await turn_future

    async def say(self, text: str) -> Turn:
        """Realtime voices have no separate text-to-speech: ask the model to read the text out."""
        if not self._started:
            raise RuntimeError("RealtimeBackend must be started before say")
        async with self._turn_lock:
            await self._maybe_resync()
            turn_future = self.turns.begin(accepting=True, source=TurnSource.SAY)
            self.turns.active.text_in_parts.append(text)
            await self._inject_context_text(SAY_PROMPT.format(text=text), respond=True)
            return await turn_future

    async def event_turn(self, event: EventRecord, *, respond: bool) -> Turn | None:
        """Inject a telemetry event silently or prompt the model to announce it."""
        if not self._started:
            raise RuntimeError("RealtimeBackend must be started before event_turn")
        if not respond:
            await self._maybe_resync()
            silent_text = format_silent_event_text(event)
            logger.debug("Injecting silent event context [%s]", event.type)
            await self._inject_context_text(silent_text, respond=False)
            return None

        async with self._turn_lock:
            await self._maybe_resync()
            prompt_text = format_proactive_event_prompt(event, self._harness)
            logger.debug("Starting proactive event_turn [%s]", event.type)
            turn_future = self.turns.begin(
                accepting=True, source=TurnSource.EVENT, optional=is_optional_event(event)
            )
            self.turns.active.text_in_parts.append(event_turn_tag(event))
            await self._inject_context_text(prompt_text, respond=True)
            return await turn_future

    async def cancel(self) -> None:
        """Flush local audio immediately, tell provider to cancel, and unblock active turn."""
        logger.debug("RealtimeBackend.cancel() called (active_turn=%s)", self.turns.active is not None)
        self.turns.accepting_response = False
        self._audio_io.flush_output()
        if self._transport is not None and self._transport.connected:
            try:
                await self._send_cancel()
            except Exception:  # best effort: the turn below is unblocked either way
                logger.debug("Sending the cancel to the provider failed", exc_info=True)
        if self.turns.active is not None:
            self.turns.active.cancelled = True
            self.turns.complete()

    async def stop(self) -> None:
        """Cancel any active response, close WebSocket transport, and mark stopped."""
        self._stopped = True
        self._started = False
        await self.cancel()
        await self._close_transport()
