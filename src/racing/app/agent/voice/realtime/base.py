"""Shared RealtimeBackend lifecycle, PTT/always-on routing, tool calls, latency, and session resync."""

from __future__ import annotations

from abc import abstractmethod
import asyncio
from dataclasses import dataclass, field
import json
import logging
import re
import time
from typing import Any, Callable, Mapping

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.voice.base import Turn, VoiceBackend
from racing.app.agent.voice.realtime.transport import (
    AiohttpWebSocketTransport,
    TransportFactory,
    WebSocketTransport,
)
from racing.app.harness import Harness
from racing.common.canonical import EventRecord, ToolResult
from racing.common.config import RealtimeConfig
from racing.common.laps import lap_completed_highlights

logger = logging.getLogger("racing.app.agent.voice.realtime")

_SILENCE_MARKERS = frozenset({"", "silent", "silence", "no response", "none"})
_TAG_RE = re.compile(r"<[^>]+>")
_OPTIONAL_EVENT_PREFIXES = ("[event:lap_completed]", "[event:position_changed]")


def _is_silence_only_text(text: str | None) -> bool:
    if text is None:
        return True
    stripped = _TAG_RE.sub("", text).strip().strip("[](){}.!?:;\"'").lower()
    return stripped in _SILENCE_MARKERS


def _is_silent_optional_turn(turn: Turn) -> bool:
    return (
        any((turn.text_in or "").startswith(prefix) for prefix in _OPTIONAL_EVENT_PREFIXES)
        and not turn.audio_out
        and not turn.tool_calls
        and _is_silence_only_text(turn.text_out)
    )


@dataclass
class _TurnAccumulator:
    """Mutable per-turn state collected from server frames while a response is in flight."""

    started_at: float
    audio_in: bytes | None = None
    text_in_parts: list[str] = field(default_factory=list)
    text_out_parts: list[str] = field(default_factory=list)
    audio_out_chunks: list[bytes] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    cancelled: bool = False
    first_audio_ms: float | None = None
    tool_ms: float = 0.0
    is_explicit: bool = False
    future: asyncio.Future[Turn] | None = None

    def to_turn(self, now_s: float) -> Turn:
        latency: dict[str, float] = {
            "tool_ms": round(self.tool_ms, 2),
            "total_ms": round(max(0.0, (now_s - self.started_at) * 1000.0), 2),
        }
        if self.first_audio_ms is not None:
            latency["first_audio_ms"] = round(self.first_audio_ms, 2)
        text_in = "".join(self.text_in_parts).strip() or None
        text_out = "".join(self.text_out_parts).strip() or None
        audio_out = b"".join(self.audio_out_chunks) if self.audio_out_chunks else None
        return Turn(
            audio_in=self.audio_in,
            text_in=text_in,
            text_out=text_out,
            audio_out=audio_out,
            tool_calls=list(self.tool_calls),
            cancelled=self.cancelled,
            latency_ms=latency,
        )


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
        ptt_enabled: bool = True,
        transport_factory: TransportFactory | None = None,
        clock: Callable[[], float] = time.monotonic,
        setup_timeout_s: float = 10.0,
    ) -> None:
        self.config = config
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
        self._idle_disconnected: bool = False
        self._resync_count: int = 0
        self._next_reconnect_at: float = 0.0
        self._reconnect_backoff_s: float = 1.0
        self._stopped: bool = False
        self._started: bool = False

        self._connect_lock = asyncio.Lock()
        self._turn_lock = asyncio.Lock()
        self._active_turn: _TurnAccumulator | None = None
        self._accepting_response: bool = False
        self._tool_followup_pending: bool = False
        self._tool_followup_timer: asyncio.TimerHandle | None = None
        self._tool_followup_timeout_s: float = 10.0
        self._on_turn_complete: Callable[[Turn], None] | None = None
        self.history: list[Turn] = []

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
        self._on_turn_complete = callback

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

    def _ensure_active_turn(
        self,
        *,
        audio_in: bytes | None = None,
        is_explicit: bool = False,
    ) -> _TurnAccumulator:
        if self._active_turn is None:
            self._active_turn = _TurnAccumulator(
                started_at=self._clock(),
                audio_in=audio_in,
                is_explicit=is_explicit,
            )
        elif audio_in is not None and self._active_turn.audio_in is None:
            self._active_turn.audio_in = audio_in
        return self._active_turn

    def _should_ignore_server_response(self) -> bool:
        return self._ptt_enabled and (self._active_turn is None or not self._accepting_response)

    def _record_input_transcript(self, text: str) -> None:
        if self._should_ignore_server_response():
            logger.debug("Ignoring stale server input transcript while no PTT turn is awaiting response")
            return
        cleaned = text.strip()
        if cleaned:
            acc = self._ensure_active_turn()
            acc.text_in_parts.append(text)

    def _record_output_text(self, text: str) -> None:
        if self._should_ignore_server_response():
            logger.debug("Ignoring stale server output text while no PTT turn is awaiting response")
            return
        if text:
            acc = self._ensure_active_turn()
            acc.text_out_parts.append(text)

    def _record_output_audio(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        if self._should_ignore_server_response():
            logger.debug("Ignoring stale server output audio (%d bytes) while no PTT turn is awaiting response", len(pcm_bytes))
            return
        acc = self._ensure_active_turn()
        if acc.first_audio_ms is None:
            acc.first_audio_ms = max(0.0, (self._clock() - acc.started_at) * 1000.0)
            logger.debug("First output audio chunk (%d bytes, first_audio_ms=%.1fms)", len(pcm_bytes), acc.first_audio_ms)
        else:
            logger.debug("Output audio chunk (%d bytes)", len(pcm_bytes))
        acc.audio_out_chunks.append(pcm_bytes)
        self._audio_io.play(
            AudioFrame(
                pcm_bytes=pcm_bytes,
                sample_rate_hz=self.output_sample_rate_hz,
                channels=1,
            )
        )

    def _execute_tool(self, name: str, args: Mapping[str, Any]) -> tuple[ToolResult, float]:
        t0 = self._clock()
        result = self._harness.call(name, args)
        elapsed_ms = max(0.0, (self._clock() - t0) * 1000.0)
        logger.info(
            "Tool call %s(%s) -> available=%s (%.1fms)%s",
            name,
            dict(args),
            result.available,
            elapsed_ms,
            "" if result.available else f" reason={result.reason}",
        )
        acc = self._ensure_active_turn()
        acc.tool_ms += elapsed_ms
        acc.tool_calls.append(
            {
                "name": name,
                "arguments": dict(args),
                "result": result.to_dict(),
            }
        )
        return result, elapsed_ms

    def _handle_barge_in(self, *, mark_cancelled: bool = True) -> None:
        logger.info("Barge-in detected; flushed output audio (mark_cancelled=%s)", mark_cancelled)
        self._audio_io.flush_output()
        if self._active_turn is not None and mark_cancelled:
            self._active_turn.cancelled = True

    def _cancel_tool_followup_timer(self) -> None:
        if self._tool_followup_timer is not None:
            self._tool_followup_timer.cancel()
            self._tool_followup_timer = None

    def _arm_tool_followup_timeout(self, acc: _TurnAccumulator) -> None:
        self._cancel_tool_followup_timer()
        loop = asyncio.get_running_loop()

        def _on_timeout() -> None:
            self._tool_followup_timer = None
            if self._active_turn is acc:
                logger.warning("Gemini tool follow-up timed out")
                self._complete_active_turn()

        self._tool_followup_timer = loop.call_later(self._tool_followup_timeout_s, _on_timeout)

    def _complete_active_turn(self) -> None:
        self._tool_followup_pending = False
        self._cancel_tool_followup_timer()
        self._accepting_response = False
        acc = self._active_turn
        self._active_turn = None
        if acc is None:
            return
        turn = acc.to_turn(self._clock())
        silent_optional = _is_silent_optional_turn(turn)
        if silent_optional:
            turn.text_out = None
        self.history.append(turn)
        if silent_optional:
            logger.debug(
                "Optional %s turn stayed silent (latency=%s)",
                turn.text_in,
                turn.latency_ms,
            )
        else:
            logger.info(
                "Turn completed (cancelled=%s, tools=%d, latency=%s) | driver=%r | engineer=%r",
                turn.cancelled,
                len(turn.tool_calls),
                turn.latency_ms,
                turn.text_in,
                turn.text_out,
            )
        if acc.future is not None and not acc.future.done():
            acc.future.set_result(turn)
        if not acc.is_explicit and self._on_turn_complete is not None:
            self._on_turn_complete(turn)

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
                acc = self._active_turn
                self._active_turn = None
                if acc is not None:
                    acc.cancelled = True
                    turn = acc.to_turn(self._clock())
                    self.history.append(turn)
                    if acc.future is not None and not acc.future.done():
                        acc.future.set_exception(exc)
            else:
                logger.exception("Realtime receive loop failed")
                self._mark_setup_complete(error=exc)
                acc = self._active_turn
                self._active_turn = None
                if acc is not None and acc.future is not None and not acc.future.done():
                    acc.future.set_exception(exc)
        finally:
            logger.debug("Realtime receive loop exited")
            if not self._setup_completed and self._setup_error is None:
                self._mark_setup_complete(
                    error=RuntimeError("Realtime WebSocket closed before session setup completed")
                )
            elif self._setup_evt is not None and not self._setup_evt.is_set():
                self._setup_evt.set()
            acc = self._active_turn
            self._active_turn = None
            if acc is not None:
                acc.cancelled = True
                turn = acc.to_turn(self._clock())
                self.history.append(turn)
                if acc.future is not None and not acc.future.done():
                    acc.future.set_result(turn)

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
        self._tool_followup_pending = False
        self._cancel_tool_followup_timer()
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
        summary_res = self._harness.call("get_race_summary", {})
        events_res = self._harness.call("get_recent_events", {"n": 5})
        types_res = self._harness.call("get_event_types", {})
        recent_turns = [
            {
                "lap": t.lap,
                "kind": t.turn_kind,
                "driver": t.text_in,
                "engineer": t.text_out,
            }
            for t in self._harness.recent_conversation(limit=6)
            if not t.cancelled
        ]
        payload = {
            "session_resync": True,
            "race_summary": summary_res.to_dict(),
            "recent_events": events_res.to_dict(),
            "subscriptions": types_res.to_dict(),
            "recent_conversation": recent_turns,
        }
        return (
            "Session reconnected cleanly. Silent race state context for continuity "
            "(do not speak until asked): "
            + json.dumps(payload, separators=(",", ":"))
        )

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
                await self._inject_context_text(summary, respond=False)
                self._resync_count += 1
                logger.info("Realtime session resynced cleanly (#%d)", self._resync_count)
            except Exception:
                self._next_reconnect_at = self._clock() + self._reconnect_backoff_s
                self._reconnect_backoff_s = min(self._reconnect_backoff_s * 2.0, 10.0)
                raise

    async def _maybe_resync(self) -> None:
        if not self._started or self._active_turn is not None:
            return
        if self._needs_reconnect():
            await self.resync_session(force=False)

    async def maybe_resync(self) -> bool:
        """Resync the session if aging/goAway-flagged while idle; return True if resynced."""
        if not self._started or self._active_turn is not None:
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

    async def prewarm_connection(self) -> None:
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
            loop = asyncio.get_running_loop()
            turn_future: asyncio.Future[Turn] = loop.create_future()
            self._accepting_response = False
            self._active_turn = _TurnAccumulator(
                started_at=self._clock(),
                audio_in=bytes(audio_clip),
                is_explicit=True,
                future=turn_future,
            )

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
            if self._active_turn is not None:
                self._active_turn.started_at = self._clock()
            self._accepting_response = True
            if self._ptt_enabled:
                await self._send_turn_end()

            return await turn_future

    def _compact_race_finish_summary(self) -> dict[str, Any] | None:
        res = self._harness.call("get_race_summary", {})
        if not res.available or not isinstance(res.data, dict):
            return None
        sess = res.data.get("session") or {}
        gaps = res.data.get("position_and_gaps") or {}
        strategy = res.data.get("strategy") or {}
        tyres = res.data.get("tyres") or {}
        raw = {
            "track": sess.get("track"),
            "session_type": sess.get("session_type"),
            "finishing_position": gaps.get("position"),
            "current_lap": sess.get("current_lap"),
            "total_laps": sess.get("total_laps"),
            "gap_to_leader_s": gaps.get("gap_to_leader_s"),
            "gap_ahead_s": gaps.get("gap_ahead_s"),
            "gap_behind_s": gaps.get("gap_behind_s"),
            "best_lap_time_ms": sess.get("best_lap_time_ms"),
            "pit_stops": strategy.get("pit_stops"),
            "tyre_compound": tyres.get("compound") if tyres.get("available") else None,
        }
        return {k: v for k, v in raw.items() if v is not None}

    def _compact_tyre_summary(self) -> dict[str, Any] | None:
        res = self._harness.call("get_tyre_status", {})
        if not res.available or not isinstance(res.data, dict):
            return None
        raw = {
            "compound": res.data.get("compound"),
            "age_laps": res.data.get("age_laps"),
            "wear_summary": res.data.get("wear_summary"),
        }
        return {k: v for k, v in raw.items() if v is not None}

    def _compact_pit_context(self) -> dict[str, Any] | None:
        res = self._harness.call("get_race_summary", {})
        if not res.available or not isinstance(res.data, dict):
            return None
        sess = res.data.get("session") or {}
        gaps = res.data.get("position_and_gaps") or {}
        tyres = res.data.get("tyres") or {}
        fuel = res.data.get("fuel") or {}
        strategy = res.data.get("strategy") or {}
        conditions = res.data.get("conditions") or {}

        curr_lap = sess.get("current_lap")
        total_laps = sess.get("total_laps")
        laps_remaining = (
            max(0, int(total_laps) - int(curr_lap))
            if (
                isinstance(curr_lap, int)
                and isinstance(total_laps, int)
                and total_laps > 0
            )
            else None
        )
        session_section = {
            k: v
            for k, v in {
                "current_lap": curr_lap,
                "total_laps": total_laps,
                "laps_remaining": laps_remaining,
            }.items()
            if v is not None
        }
        position_section = {
            k: v
            for k, v in {
                "position": gaps.get("position"),
                "gap_to_leader_s": gaps.get("gap_to_leader_s"),
                "car_ahead": gaps.get("car_ahead"),
                "gap_ahead_s": gaps.get("gap_ahead_s"),
                "car_behind": gaps.get("car_behind"),
                "gap_behind_s": gaps.get("gap_behind_s"),
            }.items()
            if v is not None
        }
        tyres_section = (
            {
                k: v
                for k, v in {
                    "compound": tyres.get("compound"),
                    "age_laps": tyres.get("age_laps"),
                    "wear_summary": tyres.get("wear_summary"),
                }.items()
                if v is not None
            }
            if tyres.get("available")
            else {}
        )
        strategy_section = {
            k: v
            for k, v in {
                "pit_stops": strategy.get("pit_stops"),
                "estimated_tyre_laps_to_cliff": strategy.get("estimated_tyre_laps_to_cliff"),
                "pit_needed_for_fuel": strategy.get("pit_needed_for_fuel"),
                "fuel_remaining_laps": fuel.get("fuel_remaining_laps") if fuel.get("available") else None,
                "fuel_margin_laps": fuel.get("margin_laps") if fuel.get("available") else None,
                "wing_damage_fl_pct": strategy.get("wing_damage_fl_pct"),
                "wing_damage_fr_pct": strategy.get("wing_damage_fr_pct"),
                "safety_car": conditions.get("safety_car"),
                "weather_condition": conditions.get("weather_condition"),
                "rain_pct": conditions.get("rain_pct"),
            }.items()
            if v is not None
        }
        context = {
            k: v
            for k, v in {
                "session": session_section,
                "position": position_section,
                "tyres": tyres_section,
                "strategy": strategy_section,
            }.items()
            if v
        }
        return context or None

    def _format_proactive_event_prompt(self, event: EventRecord) -> str:
        header = (
            "[PROACTIVE RADIO CALL — speak immediately to the driver over team radio "
            "in 1-2 short radio sentences]"
        )
        ev_json = json.dumps(event.payload, separators=(",", ":"))
        if event.type == "race_finished":
            summary = self._compact_race_finish_summary()
            summary_line = (
                f" Summary: {json.dumps(summary, separators=(',', ':'))}"
                if summary
                else ""
            )
            return (
                f"{header} Chequered flag! The race/session has finished (lap={event.lap}). "
                "Announce the finish and finishing position, tailoring your tone to the result "
                "(celebrate a win or podium, commend solid points, or encourage after a tough finish)."
                f"{summary_line} Event: {ev_json}"
            )
        if event.type == "penalty_issued":
            return (
                f"{header} Penalty or warning issued on lap {event.lap}: {ev_json}. "
                "Inform the driver clearly and concisely."
            )
        if event.type == "drs_state_changed":
            native_code = str(event.payload.get("native_code") or "").upper()
            if native_code in {"PMEN", "PMDI"}:
                label = (
                    "Partial Straight Mode enabled (restricted active aero)"
                    if native_code == "PMEN"
                    else "Partial Straight Mode ended (full Straight Mode restored)"
                )
                return (
                    f"{header} Race control update (lap={event.lap}): {label}. "
                    f"Inform the driver briefly using Straight Mode terminology. Event: {ev_json}"
                )
            if native_code in {"OVEN", "OVDI"}:
                ov_state = "enabled" if native_code == "OVEN" else "disabled"
                return (
                    f"{header} Race control update (lap={event.lap}): Overtake Mode {ov_state}. "
                    f"Inform the driver briefly. Event: {ev_json}"
                )
            enabled = event.payload.get("enabled")
            state = "enabled" if enabled is True else ("disabled" if enabled is False else "changed")
            return (
                f"{header} Race control update (lap={event.lap}): DRS {state}. "
                f"Inform the driver briefly. Event: {ev_json}"
            )
        if event.type == "tyre_wear_warning":
            tyre_summary = self._compact_tyre_summary()
            tyre_line = (
                f" Tyres: {json.dumps(tyre_summary, separators=(',', ':'))}"
                if tyre_summary
                else ""
            )
            return (
                f"{header} Tyre wear warning (lap={event.lap}): {ev_json}.{tyre_line} "
                "Warn the driver concisely with key wear details."
            )
        if event.type == "weather_change":
            return (
                f"{header} Weather or track conditions changed (lap={event.lap}): {ev_json}. "
                "Give a concise radio update on the weather direction."
            )
        if event.type == "pit_entry":
            pit_ctx = self._compact_pit_context()
            context_line = (
                f" Context: {json.dumps(pit_ctx, separators=(',', ':'))}"
                if pit_ctx
                else ""
            )
            return (
                f"{header} Player entered the pit lane (lap={event.lap}). "
                "Acknowledge pit entry concisely and note relevant current tyres, position, "
                "or remaining strategy context (e.g. laps remaining, damage, or fuel/tyre plan)."
                f"{context_line} Event: {ev_json}"
            )
        if event.type == "pit_exit":
            pit_ctx = self._compact_pit_context()
            context_line = (
                f" Context: {json.dumps(pit_ctx, separators=(',', ':'))}"
                if pit_ctx
                else ""
            )
            return (
                f"{header} Player exited the pit lane (lap={event.lap}). "
                "Update the driver concisely on: (1) fitted tyres (compound and fresh/age), "
                "(2) rejoin position and cars ahead/behind, and (3) remaining race strategy "
                "(laps remaining, pit stops done, tyre/fuel outlook to the finish)."
                f"{context_line} Event: {ev_json}"
            )
        if event.type == "lap_completed":
            highlights = lap_completed_highlights(event.payload)
            lap_num = event.payload.get("lap_number", event.lap)
            lap_time = event.payload.get("lap_time") or "unknown time"
            delta_prev = event.payload.get("delta_to_prev_ms")
            delta_text = (
                f" Delta to previous lap: {float(delta_prev) / 1000.0:+.3f}s."
                if delta_prev is not None
                else ""
            )
            highlight_text = ", ".join(highlights) if highlights else "completed"
            return (
                f"{header} Lap {lap_num} completed in {lap_time}: {highlight_text}.{delta_text} "
                f"Tell the driver in ONE short sentence. Event: {ev_json}"
            )
        if event.type == "position_changed":
            prev_pos = event.payload.get("previous_position")
            new_pos = event.payload.get("new_position")
            delta = int(event.payload.get("delta") or 0)
            if delta > 0:
                change = f"GAINED {delta} place{'s' if delta != 1 else ''}"
            elif delta < 0:
                abs_d = abs(delta)
                change = f"LOST {abs_d} place{'s' if abs_d != 1 else ''}"
            else:
                change = "changed position"
            after_pit_stop = bool(event.payload.get("after_pit_stop"))
            neighbour_parts: list[str] = []
            ahead = event.payload.get("car_ahead")
            if isinstance(ahead, dict) and ahead.get("driver_name"):
                gap_s = ahead.get("gap_s")
                gap_str = (
                    f" (+{float(gap_s):.1f}s)"
                    if isinstance(gap_s, (int, float)) and 0 < float(gap_s) < 30
                    else ""
                )
                neighbour_parts.append(
                    f"Car ahead: P{ahead.get('position')} {ahead['driver_name']}{gap_str}."
                )
            behind = event.payload.get("car_behind")
            if isinstance(behind, dict) and behind.get("driver_name"):
                gap_s = behind.get("gap_s")
                gap_str = (
                    f" (-{float(gap_s):.1f}s)"
                    if isinstance(gap_s, (int, float)) and 0 < float(gap_s) < 30
                    else ""
                )
                neighbour_parts.append(
                    f"Car behind: P{behind.get('position')} {behind['driver_name']}{gap_str}."
                )
            neighbours = " ".join(neighbour_parts)
            pit_suffix = " after the pit stop" if after_pit_stop else ""
            neighbour_section = f"{neighbours} " if neighbours else ""
            return (
                f"{header} Position update (lap={event.lap}): the driver {change}: "
                f"P{prev_pos} \u2192 P{new_pos}{pit_suffix}. {neighbour_section}"
                "Confirm the new position and how many places were gained or lost in ONE short sentence. "
                f"Never say there was no position change. Event: {ev_json}"
            )
        return (
            f"{header} Race event [{event.type}] (lap={event.lap}, critical={event.critical}): "
            f"{ev_json}"
        )

    async def event_turn(self, event: EventRecord, *, respond: bool) -> Turn | None:
        """Inject a telemetry event silently or prompt the model to announce it."""
        if not self._started:
            raise RuntimeError("RealtimeBackend must be started before event_turn")
        if not respond:
            text = f"Race event [{event.type}] (lap={event.lap}, critical={event.critical}): {json.dumps(event.payload)}"
            await self._maybe_resync()
            silent_text = f"[Silent background update — do not announce or respond to this] {text}"
            logger.debug("Injecting silent event context [%s]", event.type)
            await self._inject_context_text(silent_text, respond=False)
            return None

        async with self._turn_lock:
            await self._maybe_resync()
            prompt_text = self._format_proactive_event_prompt(event)
            logger.debug("Starting proactive event_turn [%s]", event.type)
            loop = asyncio.get_running_loop()
            turn_future: asyncio.Future[Turn] = loop.create_future()
            self._active_turn = _TurnAccumulator(
                started_at=self._clock(),
                is_explicit=True,
                future=turn_future,
            )
            self._active_turn.text_in_parts.append(f"[event:{event.type}]")
            self._accepting_response = True
            await self._inject_context_text(prompt_text, respond=True)
            return await turn_future

    async def cancel(self) -> None:
        """Flush local audio immediately, tell provider to cancel, and unblock active turn."""
        logger.debug("RealtimeBackend.cancel() called (active_turn=%s)", self._active_turn is not None)
        self._accepting_response = False
        self._audio_io.flush_output()
        if self._transport is not None and self._transport.connected:
            try:
                await self._send_cancel()
            except Exception:
                pass
        if self._active_turn is not None:
            self._active_turn.cancelled = True
            self._complete_active_turn()

    async def stop(self) -> None:
        """Cancel any active response, close WebSocket transport, and mark stopped."""
        self._stopped = True
        self._started = False
        await self.cancel()
        await self._close_transport()
