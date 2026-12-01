"""TurnScheduler, priority queues, CancellationToken, callout preemption, and re-queueing."""

from __future__ import annotations

import asyncio
import heapq
import logging
import time
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Callable

from racing.app.agent.audio.callouts import CalloutLibrary
from racing.app.agent.audio.io import AudioIO
from racing.app.agent.audio.player import AudioFrame
from racing.app.agent.voice.base import Turn, TurnSource, VoiceBackend
from racing.app.harness import EventRecord

logger = logging.getLogger("racing.app.agent.scheduler")


class CancellationToken:
    """Co-operative cancellation handle shared across one active turn's stages."""

    def __init__(self) -> None:
        self._cancelled = False
        self._reason: str | None = None
        self._event: asyncio.Event | None = None
        self._callbacks: list[Callable[[], None]] = []

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str | None:
        return self._reason

    def on_cancel(self, callback: Callable[[], None]) -> None:
        """Register a synchronous callback invoked when cancelled."""
        if self._cancelled:
            callback()
            return
        self._callbacks.append(callback)

    def cancel(self, reason: str = "cancelled") -> None:
        """Mark cancelled, wake waiters, and notify registered callbacks."""
        if self._cancelled:
            return
        self._cancelled = True
        self._reason = reason
        if self._event is not None:
            self._event.set()
        callbacks = list(self._callbacks)
        self._callbacks.clear()
        for cb in callbacks:
            cb()

    async def wait(self) -> None:
        """Suspend until cancelled."""
        if self._cancelled:
            return
        if self._event is None:
            self._event = asyncio.Event()
        if not self._cancelled:
            await self._event.wait()


class TurnKind(str, Enum):
    """Category of speech item managed by TurnScheduler."""

    DRIVER = "driver"
    FIXED_CALLOUT = "fixed_callout"
    PROACTIVE_LLM = "proactive_llm"


class TurnPriority(IntEnum):
    """Lower numeric value = higher scheduling priority."""

    DRIVER = 10
    FIXED_CALLOUT_CRITICAL = 20
    FIXED_CALLOUT = 30
    PROACTIVE_LLM = 40


@dataclass
class ScheduledTurn:
    """Priority-queued speech item with expiry tracking and completion Future."""

    kind: TurnKind
    priority: TurnPriority
    seq: int
    critical: bool = False
    valid_until: float | None = None
    future: asyncio.Future[Turn | None] | None = None

    @property
    def event(self) -> EventRecord | None:
        """The event this item speaks about (None for a driver turn)."""
        return None

    def is_expired(self, now_s: float) -> bool:
        """Return True if this item has passed its valid_until deadline."""
        return self.valid_until is not None and now_s > self.valid_until

    def __lt__(self, other: ScheduledTurn) -> bool:
        if self.priority != other.priority:
            return self.priority < other.priority
        return self.seq < other.seq


@dataclass(kw_only=True)
class DriverTurn(ScheduledTurn):
    audio_clip: bytes = b""
    text: str | None = None  # a typed message instead of a clip
    say: bool = False  # read ``text`` out as given (a voice test) instead of answering it


@dataclass(kw_only=True)
class CalloutTurn(ScheduledTurn):
    callout_event: EventRecord
    clip: AudioFrame | None = None

    @property
    def event(self) -> EventRecord:
        return self.callout_event


@dataclass(kw_only=True)
class EventTurn(ScheduledTurn):
    proactive_event: EventRecord

    @property
    def event(self) -> EventRecord:
        return self.proactive_event


def _should_preempt(incoming: ScheduledTurn, active: ScheduledTurn) -> bool:
    """Return True if incoming should immediately interrupt active speech."""
    if incoming.kind == TurnKind.DRIVER:
        return True
    if incoming.kind == TurnKind.FIXED_CALLOUT:
        if incoming.critical:
            return (
                active.kind == TurnKind.PROACTIVE_LLM
                or active.kind == TurnKind.DRIVER
                or (active.kind == TurnKind.FIXED_CALLOUT and not active.critical)
            )
        return active.kind == TurnKind.PROACTIVE_LLM
    return False


def _about(turn: Turn | None, event: EventRecord) -> Turn | None:
    """Tag ``turn`` with the event it spoke about, so the GUI can show what each event led to."""
    if turn is not None and turn.event_id is None:
        turn.event_id = event.id
    return turn


class TurnScheduler:
    """Coordinates exclusive audio output ownership across driver, callout, and proactive turns."""

    def __init__(
        self,
        *,
        backend: VoiceBackend,
        audio_io: AudioIO,
        callouts: CalloutLibrary | None = None,
        clock: Callable[[], float] = time.time,
        callout_chunk_ms: int = 30,
        callout_chunk_delay_s: float = 0.0,
        on_turn_complete: Callable[[Turn], None] | None = None,
    ) -> None:
        self._backend = backend
        self._audio_io = audio_io
        self._callouts = callouts or CalloutLibrary()
        self._clock = clock
        self._callout_chunk_ms = max(10, int(callout_chunk_ms))
        self._callout_chunk_delay_s = max(0.0, float(callout_chunk_delay_s))
        self.on_turn_complete = on_turn_complete

        self._queue: list[ScheduledTurn] = []
        self._seq: int = 0
        self._ptt_held: bool = False
        self._started: bool = False
        self._stopped: bool = False
        self._wakeup: asyncio.Event | None = None
        self._worker_task: asyncio.Task[None] | None = None

        self._active_item: ScheduledTurn | None = None
        self._active_token: CancellationToken | None = None
        self._active_task: asyncio.Task[Turn | None] | None = None
        self._requeue_active: bool = False

        self.dropped_expired_count: int = 0
        self.requeued_callout_count: int = 0
        self.alert_tone_count: int = 0

    @property
    def ptt_held(self) -> bool:
        """Return True while push-to-talk is held down."""
        return self._ptt_held

    @property
    def active_item(self) -> ScheduledTurn | None:
        """Currently executing ScheduledTurn, if any."""
        return self._active_item

    @property
    def queued_count(self) -> int:
        """Number of items currently waiting in the priority queue."""
        return len(self._queue)

    def _wake_worker(self) -> None:
        if self._wakeup is not None:
            self._wakeup.set()

    def _ensure_started_in_loop(self) -> None:
        if self._started and self._worker_task is not None and not self._worker_task.done():
            return
        self._stopped = False
        self._started = True
        self._wakeup = asyncio.Event()
        self._worker_task = asyncio.create_task(self._worker_loop())

    async def start(self) -> None:
        """Start the background priority dispatch loop."""
        self._ensure_started_in_loop()

    def _resolve_future(self, fut: asyncio.Future[Turn | None] | None, value: Turn | None) -> None:
        if fut is not None and not fut.done():
            fut.set_result(value)

    def _prune_expired_locked(self, now_s: float) -> None:
        if not self._queue:
            return
        kept: list[ScheduledTurn] = []
        for item in self._queue:
            if item.is_expired(now_s):
                self.dropped_expired_count += 1
                self._resolve_future(item.future, None)
            else:
                kept.append(item)
        if len(kept) != len(self._queue):
            heapq.heapify(kept)
            self._queue = kept

    def _drop_queued_kinds(self, kinds: set[TurnKind]) -> int:
        if not self._queue:
            return 0
        kept: list[ScheduledTurn] = []
        dropped = 0
        for item in self._queue:
            if item.kind in kinds:
                dropped += 1
                self._resolve_future(item.future, None)
            else:
                kept.append(item)
        if len(kept) != len(self._queue):
            heapq.heapify(kept)
            self._queue = kept
        return dropped

    def _drop_queued_proactive(self) -> int:
        return self._drop_queued_kinds({TurnKind.PROACTIVE_LLM})

    def drop_queued_proactive(self) -> int:
        """Drop all queued proactive LLM turns and log if any were discarded."""
        dropped = self._drop_queued_proactive()
        if dropped:
            logger.info("Dropped %d queued proactive LLM turn(s)", dropped)
        return dropped

    def _next_ready_index(self) -> ScheduledTurn | None:
        """Pop highest-priority runnable item respecting ptt_held."""
        self._prune_expired_locked(self._clock())
        if not self._queue:
            return None
        if self._ptt_held:
            return None
        return heapq.heappop(self._queue)

    async def cancel_current(
        self,
        *,
        reason: str = "cancelled",
        requeue_callout: bool = False,
    ) -> None:
        """Cancel the currently speaking turn, flush audio, and wait for teardown."""
        token = self._active_token
        active = self._active_item
        task = self._active_task

        if active is not None:
            logger.info(
                "Cancelling active turn (kind=%s, reason=%s, requeue_callout=%s)",
                active.kind.value,
                reason,
                requeue_callout,
            )

        if (
            requeue_callout
            and active is not None
            and active.kind == TurnKind.FIXED_CALLOUT
            and not active.is_expired(self._clock())
        ):
            self._requeue_active = True

        if token is not None:
            token.cancel(reason=reason)
        try:
            await self._backend.cancel()
        except Exception:
            pass
        self._audio_io.flush_output()

        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=0.15)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    async def on_ptt_press(self) -> None:
        """Preempt active speech, drop queued proactive/driver turns, and re-queue unexpired callouts."""
        self._ensure_started_in_loop()
        self._ptt_held = True
        dropped = self._drop_queued_kinds({TurnKind.PROACTIVE_LLM, TurnKind.DRIVER})
        logger.debug("Scheduler on_ptt_press (dropped_turns=%d, queued=%d)", dropped, len(self._queue))
        await self.cancel_current(reason="ptt_press", requeue_callout=True)

    async def on_ptt_release(self) -> None:
        """Release PTT hold, prune expired callouts, and allow queued items to play."""
        self._ensure_started_in_loop()
        self._ptt_held = False
        self._prune_expired_locked(self._clock())
        logger.debug("Scheduler on_ptt_release (queued=%d)", len(self._queue))
        self._wake_worker()

    async def submit(self, item: ScheduledTurn) -> asyncio.Future[Turn | None]:
        """Enqueue a ScheduledTurn enforcing expiry, PTT-hold alert tones, and preemption."""
        self._ensure_started_in_loop()
        loop = asyncio.get_running_loop()
        if item.future is None:
            item.future = loop.create_future()

        now = self._clock()
        if item.is_expired(now):
            self.dropped_expired_count += 1
            logger.info(
                "Scheduler dropped expired item (kind=%s, event=%s)",
                item.kind.value,
                item.event.type if item.event is not None else None,
            )
            self._resolve_future(item.future, None)
            return item.future

        if self._ptt_held:
            if item.kind == TurnKind.PROACTIVE_LLM:
                logger.debug(
                    "Dropped proactive LLM item while PTT held (event=%s)",
                    item.event.type if item.event is not None else None,
                )
                self._resolve_future(item.future, None)
                return item.future
            if item.kind == TurnKind.FIXED_CALLOUT and item.critical:
                logger.info(
                    "Playing critical alert tone while PTT held (event=%s)",
                    item.event.type if item.event is not None else None,
                )
                self._audio_io.play_clip(self._callouts.get_alert_tone())
                self.alert_tone_count += 1
            heapq.heappush(self._queue, item)
            logger.debug(
                "Queued item while PTT held (kind=%s, priority=%s, seq=%d, queued=%d)",
                item.kind.value,
                item.priority.name,
                item.seq,
                len(self._queue),
            )
            return item.future

        if item.kind == TurnKind.DRIVER:
            dropped = self._drop_queued_proactive()
            if dropped:
                logger.debug("Driver turn dropped %d queued proactive turn(s)", dropped)

        if self._active_item is not None and _should_preempt(item, self._active_item):
            requeue = (
                self._active_item.kind == TurnKind.FIXED_CALLOUT
                and item.kind == TurnKind.DRIVER
            )
            logger.info(
                "Scheduler preempting active %s with incoming %s (requeue=%s)",
                self._active_item.kind.value,
                item.kind.value,
                requeue,
            )
            await self.cancel_current(
                reason=f"preempted_by_{item.kind.value}",
                requeue_callout=requeue,
            )

        heapq.heappush(self._queue, item)
        logger.debug(
            "Scheduler queued %s (priority=%s, seq=%d, event=%s, queued=%d)",
            item.kind.value,
            item.priority.name,
            item.seq,
            item.event.type if item.event is not None else None,
            len(self._queue),
        )
        self._wake_worker()
        return item.future

    async def submit_driver_turn(self, audio_clip: bytes) -> asyncio.Future[Turn | None]:
        """Schedule a driver turn at highest priority."""
        self._seq += 1
        return await self.submit(
            DriverTurn(
                kind=TurnKind.DRIVER,
                priority=TurnPriority.DRIVER,
                seq=self._seq,
                audio_clip=bytes(audio_clip),
            )
        )

    async def submit_driver_text(self, text: str) -> asyncio.Future[Turn | None]:
        """Schedule a typed driver message, at the same priority as a spoken one."""
        self._seq += 1
        return await self.submit(
            DriverTurn(kind=TurnKind.DRIVER, priority=TurnPriority.DRIVER, seq=self._seq, text=text)
        )

    async def submit_say(self, text: str) -> asyncio.Future[Turn | None]:
        """Schedule reading ``text`` out (a voice test), at driver priority."""
        self._seq += 1
        return await self.submit(
            DriverTurn(kind=TurnKind.DRIVER, priority=TurnPriority.DRIVER, seq=self._seq, text=text, say=True)
        )

    async def submit_fixed_callout(
        self,
        event: EventRecord,
        *,
        clip: AudioFrame | None = None,
    ) -> asyncio.Future[Turn | None]:
        """Schedule a fixed-audio event callout (critical callouts outrank non-critical ones)."""
        self._seq += 1
        prio = (
            TurnPriority.FIXED_CALLOUT_CRITICAL
            if event.critical
            else TurnPriority.FIXED_CALLOUT
        )
        return await self.submit(
            CalloutTurn(
                kind=TurnKind.FIXED_CALLOUT,
                priority=prio,
                seq=self._seq,
                callout_event=event,
                clip=clip,
                critical=bool(event.critical),
                valid_until=event.valid_until,
            )
        )

    async def submit_proactive_turn(self, event: EventRecord) -> asyncio.Future[Turn | None]:
        """Schedule a proactive LLM event turn at lowest priority."""
        self._seq += 1
        return await self.submit(
            EventTurn(
                kind=TurnKind.PROACTIVE_LLM,
                priority=TurnPriority.PROACTIVE_LLM,
                seq=self._seq,
                proactive_event=event,
                critical=bool(event.critical),
                valid_until=event.valid_until,
            )
        )

    def _callout_turn(self, item: CalloutTurn, played: bytearray, *, cancelled: bool) -> Turn:
        return Turn(
            text_in=f"[callout:{item.event.type}]",
            source=TurnSource.CALLOUT,
            text_out=self._callouts.describe_event(item.event),
            audio_out=bytes(played) or None,
            cancelled=cancelled,
        )

    async def _run_fixed_callout(
        self,
        item: CalloutTurn,
        token: CancellationToken,
    ) -> Turn:
        frame = item.clip or self._callouts.clip_for_event(item.event)
        pcm = frame.pcm_bytes
        chunk_bytes = max(frame.fmt.frame_bytes, frame.fmt.ms_to_bytes(self._callout_chunk_ms))
        played = bytearray()

        for offset in range(0, len(pcm), chunk_bytes):
            if token.is_cancelled:
                self._audio_io.flush_output()
                return self._callout_turn(item, played, cancelled=True)
            piece = pcm[offset : offset + chunk_bytes]
            self._audio_io.play(
                AudioFrame(
                    pcm_bytes=piece,
                    sample_rate_hz=frame.sample_rate_hz,
                    channels=frame.channels,
                    sample_width_bytes=frame.sample_width_bytes,
                )
            )
            played.extend(piece)
            if self._callout_chunk_delay_s > 0:
                try:
                    await asyncio.wait_for(token.wait(), timeout=self._callout_chunk_delay_s)
                except asyncio.TimeoutError:
                    pass
                if token.is_cancelled:
                    self._audio_io.flush_output()
                    return self._callout_turn(item, played, cancelled=True)
            else:
                await asyncio.sleep(0)

        return self._callout_turn(item, played, cancelled=token.is_cancelled)

    async def _execute_item(
        self,
        item: ScheduledTurn,
        token: CancellationToken,
    ) -> Turn | None:
        if isinstance(item, DriverTurn):
            if item.text is not None:
                return await (self._backend.say(item.text) if item.say else self._backend.text_turn(item.text))
            return await self._backend.driver_turn(item.audio_clip)
        if isinstance(item, CalloutTurn):
            return _about(await self._run_fixed_callout(item, token), item.event)
        if isinstance(item, EventTurn):
            return _about(await self._backend.event_turn(item.event, respond=True), item.event)
        raise TypeError(f"Unknown scheduled item {type(item).__name__}")

    async def _worker_loop(self) -> None:
        while not self._stopped:
            item = await self._wait_for_next_item()
            if item is None:
                continue
            self._log_item_start(item)
            result, exc, requeue = await self._run_active(item)
            if requeue and item.kind == TurnKind.FIXED_CALLOUT:
                self._requeue_or_expire_callout(item)
            elif exc is not None:
                if item.future is not None and not item.future.done():
                    item.future.set_exception(exc)
            else:
                self._finish_item(item, result)

    async def _wait_for_next_item(self) -> ScheduledTurn | None:
        """The next ready item, or None after waiting for a wakeup (or when stopped)."""
        assert self._wakeup is not None
        item = self._next_ready_index()
        if item is not None:
            return item
        self._wakeup.clear()
        if self._stopped:
            return None
        # Re-check after clearing the event so a wakeup between the two checks is not missed.
        item = self._next_ready_index()
        if item is None:
            await self._wakeup.wait()
        return item

    @staticmethod
    def _log_item_start(item: ScheduledTurn) -> None:
        if item.kind == TurnKind.FIXED_CALLOUT and item.event is not None:
            logger.info("Speaking fixed callout [%s] (critical=%s)", item.event.type, item.critical)
        elif item.kind == TurnKind.PROACTIVE_LLM and item.event is not None:
            logger.info("Starting proactive LLM turn for [%s] (critical=%s)", item.event.type, item.critical)
        else:
            logger.debug("Executing scheduled turn (kind=%s, seq=%d)", item.kind.value, item.seq)

    async def _run_active(self, item: ScheduledTurn) -> tuple[Turn | None, Exception | None, bool]:
        """Run ``item`` as the active, cancellable turn: (result, error, whether to requeue it)."""
        token = CancellationToken()
        self._active_item = item
        self._active_token = token
        self._requeue_active = False
        task = asyncio.create_task(self._execute_item(item, token))
        self._active_task = task
        result: Turn | None = None
        exc_caught: Exception | None = None
        try:
            result = await task
        except asyncio.CancelledError:
            if self._stopped:
                self._resolve_future(item.future, None)
                raise
            result = Turn(cancelled=True)
        except Exception as exc:
            exc_caught = exc
            logger.exception("Scheduled turn %s raised an error", item.kind.value)
        finally:
            should_requeue = self._requeue_active
            self._requeue_active = False
            self._active_item = None
            self._active_token = None
            self._active_task = None
        return result, exc_caught, should_requeue

    def _requeue_or_expire_callout(self, item: ScheduledTurn) -> None:
        """An interrupted callout plays again later, unless it has expired meanwhile."""
        event_type = item.event.type if item.event is not None else None
        if item.is_expired(self._clock()):
            self.dropped_expired_count += 1
            logger.info("Interrupted callout [%s] expired; not requeuing", event_type)
            self._resolve_future(item.future, None)
            return
        self.requeued_callout_count += 1
        logger.info(
            "Requeued interrupted callout [%s] (requeue_count=%d)", event_type, self.requeued_callout_count
        )
        heapq.heappush(self._queue, item)

    def _finish_item(self, item: ScheduledTurn, result: Turn | None) -> None:
        logger.debug(
            "Scheduled turn finished (kind=%s, seq=%d, cancelled=%s)",
            item.kind.value,
            item.seq,
            result.cancelled if result is not None else None,
        )
        if result is not None and self.on_turn_complete is not None:
            self.on_turn_complete(result)
        self._resolve_future(item.future, result)

    async def stop(self) -> None:
        """Stop the scheduler, cancel any active speech, and drop queued futures."""
        self._stopped = True
        self._started = False
        await self.cancel_current(reason="scheduler_stop", requeue_callout=False)
        for item in self._queue:
            self._resolve_future(item.future, None)
        self._queue.clear()
        self._wake_worker()
        worker = self._worker_task
        self._worker_task = None
        if worker is not None and not worker.done():
            try:
                await asyncio.wait_for(worker, timeout=0.2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if not worker.done():
                    worker.cancel()
                    try:
                        await worker
                    except asyncio.CancelledError:
                        pass
