"""RaceEngineerAgent orchestrating Harness, AudioIO, PushToTalk, and VoiceBackend."""

from __future__ import annotations

import asyncio
from typing import Any

from racing.app.agent.audio.io import AudioIO
from racing.app.agent.audio.ptt import CapturedClip, PushToTalk
from racing.app.agent.prompt import build_system_prompt
from racing.app.agent.voice.base import Turn, VoiceBackend
from racing.app.harness import Harness
from racing.common.canonical import EventRecord


class RaceEngineerAgent:
    """Coordinates push-to-talk clips, harness events, audio I/O, and the VoiceBackend."""

    def __init__(
        self,
        *,
        harness: Harness,
        backend: VoiceBackend,
        audio_io: AudioIO,
        ptt: PushToTalk | None = None,
        system_prompt: str | None = None,
    ) -> None:
        self.harness = harness
        self.backend = backend
        self.audio_io = audio_io
        self.ptt = ptt
        self.system_prompt = system_prompt or build_system_prompt()
        self.completed_turns: list[Turn] = []
        self._started = False
        self._stop_requested = False
        self._turn_lock = asyncio.Lock()
        self._active_turn_task: asyncio.Task[Turn] | None = None
        self._recorded_turn_ids: set[int] = set()

    @property
    def is_started(self) -> bool:
        """Return True after start() completes and before stop()."""
        return self._started

    def _record_turn(self, turn: Turn) -> None:
        ident = id(turn)
        if ident not in self._recorded_turn_ids:
            self._recorded_turn_ids.add(ident)
            self.completed_turns.append(turn)

    async def start(self) -> None:
        """Open AudioIO and initialize VoiceBackend with capability-filtered harness tools."""
        if self._started:
            return
        self._stop_requested = False
        self.audio_io.start()
        self.backend.set_turn_callback(self._record_turn)
        tools = self.harness.list_tools(provider=self.backend.provider_schema)
        await self.backend.start(tools, self.system_prompt)
        self._started = True

    async def on_audio_chunk(self, pcm_chunk: bytes, *, sample_rate_hz: int = 16000) -> None:
        """Forward live microphone PCM chunks to VoiceBackend when PTT gating is disabled."""
        if not self._started:
            await self.start()
        await self.backend.stream_audio(pcm_chunk, sample_rate_hz=sample_rate_hz)

    async def on_driver_clip(self, audio: bytes) -> Turn:
        """Run one driver push-to-talk turn through the active VoiceBackend."""
        if not self._started:
            await self.start()
        if self._active_turn_task is not None and not self._active_turn_task.done():
            await self.cancel_current()
        async with self._turn_lock:
            task = asyncio.create_task(self.backend.driver_turn(audio))
            self._active_turn_task = task
            try:
                turn = await task
            except asyncio.CancelledError:
                await self.backend.cancel()
                raise
            finally:
                if self._active_turn_task is task:
                    self._active_turn_task = None
        self._record_turn(turn)
        return turn

    async def on_event(self, event: EventRecord, *, respond: bool = False) -> Turn | None:
        """Forward a telemetry event to the VoiceBackend silently or with a spoken response."""
        if not self._started:
            await self.start()
        async with self._turn_lock:
            turn = await self.backend.event_turn(event, respond=respond)
        if turn is not None:
            self._record_turn(turn)
        return turn

    async def cancel_current(self) -> None:
        """Cancel any in-flight backend response and flush queued audio output."""
        await self.backend.cancel()
        self.audio_io.flush_output()

    async def stop(self) -> None:
        """Stop the agent loop, PTT listener, backend session, and audio streams."""
        self._stop_requested = True
        if self.ptt is not None:
            self.ptt.stop()
        await self.cancel_current()
        task = self._active_turn_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=0.1)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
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
        try:
            while not self._stop_requested:
                for event in self.harness.poll_events():
                    await self.on_event(event, respond=False)

                if barge_in_event.is_set():
                    barge_in_event.clear()
                    await self.cancel_current()

                while not audio_queue.empty():
                    chunk = audio_queue.get_nowait()
                    sample_rate = self.ptt.fmt.sample_rate_hz if self.ptt is not None else 16000
                    await self.on_audio_chunk(chunk, sample_rate_hz=sample_rate)

                while not clip_queue.empty():
                    clip_bytes = clip_queue.get_nowait()
                    await self.on_driver_clip(clip_bytes)

                if deadline is not None and loop.time() >= deadline:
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
