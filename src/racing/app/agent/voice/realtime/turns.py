"""The turn in flight on a realtime session: what the server said, played, and called."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.voice.base import Turn, TurnSource
from racing.app.agent.voice.events import is_silent_optional_turn
from racing.app.agent.voice.tool_executor import ToolExecutor
from racing.app.harness import Harness, ToolResult
from racing.common.units import elapsed_ms

logger = logging.getLogger("racing.app.agent.voice.realtime")


@dataclass
class TurnAccumulator:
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
    source: TurnSource = TurnSource.DRIVER
    optional: bool = False

    def to_turn(self, now_s: float) -> Turn:
        latency: dict[str, float] = {
            "tool_ms": round(self.tool_ms, 2),
            "total_ms": round(elapsed_ms(self.started_at, now_s), 2),
        }
        if self.first_audio_ms is not None:
            latency["first_audio_ms"] = round(self.first_audio_ms, 2)
        return Turn(
            source=self.source,
            optional=self.optional,
            audio_in=self.audio_in,
            text_in="".join(self.text_in_parts).strip() or None,
            text_out="".join(self.text_out_parts).strip() or None,
            audio_out=b"".join(self.audio_out_chunks) if self.audio_out_chunks else None,
            tool_calls=list(self.tool_calls),
            cancelled=self.cancelled,
            latency_ms=latency,
        )


class RealtimeTurns:
    """Collects the active turn from server frames and completes it.

    With push-to-talk, frames that arrive while no turn awaits a response are stale and
    dropped. Without it, server VAD starts turns on its own and completed ones go to
    ``on_turn_complete``.
    """

    def __init__(
        self,
        *,
        harness: Harness,
        audio_io: AudioIO,
        clock: Callable[[], float],
        ptt_enabled: bool,
        output_sample_rate_hz: int,
        tool_followup_timeout_s: float = 10.0,
    ) -> None:
        self._harness = harness
        self._audio_io = audio_io
        self._clock = clock
        self.ptt_enabled = ptt_enabled
        self.output_sample_rate_hz = output_sample_rate_hz
        self.tool_followup_timeout_s = tool_followup_timeout_s
        self.active: TurnAccumulator | None = None
        self.accepting_response = False
        self.tool_followup_pending = False
        self._followup_timer: asyncio.TimerHandle | None = None
        self.on_turn_complete: Callable[[Turn], None] | None = None
        self.history: list[Turn] = []

    # ------------------------------------------------------------------ starting a turn

    def begin(self, *, accepting: bool, **fields: Any) -> asyncio.Future[Turn]:
        """Start an explicit turn (driver or event) whose result the caller awaits."""
        future: asyncio.Future[Turn] = asyncio.get_running_loop().create_future()
        self.accepting_response = accepting
        self.active = TurnAccumulator(started_at=self._clock(), is_explicit=True, future=future, **fields)
        return future

    def ensure(self) -> TurnAccumulator:
        if self.active is None:
            self.active = TurnAccumulator(started_at=self._clock())
        return self.active

    def ignore_response(self) -> bool:
        return self.ptt_enabled and (self.active is None or not self.accepting_response)

    # ------------------------------------------------------------------ server frames

    def record_input_transcript(self, text: str) -> None:
        if self.ignore_response():
            logger.debug("Ignoring stale server input transcript while no PTT turn is awaiting response")
            return
        if text.strip():
            self.ensure().text_in_parts.append(text)

    def record_output_text(self, text: str) -> None:
        if self.ignore_response():
            logger.debug("Ignoring stale server output text while no PTT turn is awaiting response")
            return
        if text:
            self.ensure().text_out_parts.append(text)

    def record_output_audio(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        if self.ignore_response():
            logger.debug("Ignoring stale server output audio (%d bytes) while no PTT turn is awaiting response",
                         len(pcm_bytes))
            return
        acc = self.ensure()
        if acc.first_audio_ms is None:
            acc.first_audio_ms = elapsed_ms(acc.started_at, self._clock())
            logger.debug("First output audio chunk (%d bytes, first_audio_ms=%.1fms)", len(pcm_bytes),
                         acc.first_audio_ms)
        else:
            logger.debug("Output audio chunk (%d bytes)", len(pcm_bytes))
        acc.audio_out_chunks.append(pcm_bytes)
        self._audio_io.play(AudioFrame(pcm_bytes=pcm_bytes, sample_rate_hz=self.output_sample_rate_hz, channels=1))

    def execute_tool(self, name: str, args: Mapping[str, Any]) -> tuple[ToolResult, float]:
        call = ToolExecutor(self._harness, self._clock).call(name, args)
        acc = self.ensure()
        acc.tool_ms += call.elapsed_ms
        acc.tool_calls.append(call.to_turn_entry())
        return call.result, call.elapsed_ms

    def barge_in(self, *, mark_cancelled: bool = True) -> None:
        logger.info("Barge-in detected; flushed output audio (mark_cancelled=%s)", mark_cancelled)
        self._audio_io.flush_output()
        if self.active is not None and mark_cancelled:
            self.active.cancelled = True

    # ------------------------------------------------------------------ tool follow-up

    def cancel_followup_timer(self) -> None:
        if self._followup_timer is not None:
            self._followup_timer.cancel()
            self._followup_timer = None

    def arm_followup_timeout(self, acc: TurnAccumulator) -> None:
        """Complete ``acc`` if the model never answers after its tool results."""
        self.cancel_followup_timer()

        def _on_timeout() -> None:
            self._followup_timer = None
            if self.active is acc:
                logger.warning("Gemini tool follow-up timed out")
                self.complete()

        self._followup_timer = asyncio.get_running_loop().call_later(self.tool_followup_timeout_s, _on_timeout)

    def reset_followup(self) -> None:
        self.tool_followup_pending = False
        self.cancel_followup_timer()

    # ------------------------------------------------------------------ ending a turn

    def complete(self) -> None:
        self.reset_followup()
        self.accepting_response = False
        acc, self.active = self.active, None
        if acc is None:
            return
        turn = acc.to_turn(self._clock())
        silent_optional = is_silent_optional_turn(turn)
        if silent_optional:
            turn.text_out = None
        self.history.append(turn)
        if silent_optional:
            logger.debug("Optional %s turn stayed silent (latency=%s)", turn.text_in, turn.latency_ms)
        else:
            logger.info(
                "Turn completed (cancelled=%s, tools=%d, latency=%s) | driver=%r | engineer=%r",
                turn.cancelled, len(turn.tool_calls), turn.latency_ms, turn.text_in, turn.text_out,
            )
        if acc.future is not None and not acc.future.done():
            acc.future.set_result(turn)
        if not acc.is_explicit and self.on_turn_complete is not None:
            self.on_turn_complete(turn)

    def abandon(self, *, error: BaseException | None = None, record: bool = True) -> None:
        """Drop the active turn when the connection ends: cancelled, kept in the history if ``record``.

        Its awaiting caller gets ``error`` if given, else the cancelled turn.
        """
        acc, self.active = self.active, None
        if acc is None:
            return
        turn: Turn | None = None
        if record:
            acc.cancelled = True
            turn = acc.to_turn(self._clock())
            self.history.append(turn)
        if acc.future is None or acc.future.done():
            return
        if error is not None:
            acc.future.set_exception(error)
        elif turn is not None:
            acc.future.set_result(turn)
