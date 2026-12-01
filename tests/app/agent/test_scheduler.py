"""Phase 3 V3 tests: CalloutLibrary, CancellationToken, TurnScheduler priorities, preemption, and re-queueing."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
import wave
from collections import deque
from pathlib import Path

import numpy as np

from racing.app.agent import (
    RaceEngineerAgent,
    TurnScheduler,
)
from racing.app.agent.audio import (
    FIXED_CALLOUT_EVENT_TYPES,
    STANDARD_CALLOUT_FILES,
    AudioFormat,
    AudioFrame,
    AudioInputStream,
    AudioIO,
    CalloutLibrary,
    KeyboardBackend,
    MemoryAudioOutputStream,
    PushToTalk,
    key_name_to_vk,
    load_wav_frame,
    save_wav,
    synthesize_alert_tone,
)
from racing.app.agent.voice import (
    FakeVoiceBackend,
    ScriptedTurn,
    Turn,
    synthesize_tone_pcm,
)
from racing.app.harness import LocalHarness
from racing.app.harness.records import EventRecord
from racing.common.config import PushToTalkConfig, load_config
from tests.support.fakes import FakeClock


class _FakeAudioInputStream(AudioInputStream):
    def __init__(self, fmt: AudioFormat = AudioFormat()) -> None:
        self.fmt = fmt
        self.started = False
        self.stopped = False
        self._chunks: deque[bytes] = deque()

    def push_chunk(self, pcm: bytes) -> None:
        self._chunks.append(pcm)

    def start(self) -> None:
        self.started = True

    def read_available(self) -> bytes:
        if not self._chunks:
            return b""
        data = b"".join(self._chunks)
        self._chunks.clear()
        return data

    def stop(self) -> None:
        self.stopped = True


class _FakeKeyboardBackend(KeyboardBackend):
    def __init__(self) -> None:
        self.held_vks: set[int] = set()

    def press(self, key_name: str) -> None:
        self.held_vks.add(key_name_to_vk(key_name))

    def release(self, key_name: str) -> None:
        self.held_vks.discard(key_name_to_vk(key_name))

    def is_key_down(self, vk: int) -> bool:
        return int(vk) in self.held_vks

    def pressed_vks(self) -> set[int]:
        return set(self.held_vks)


class _RecordingBackend(FakeVoiceBackend):
    """FakeVoiceBackend allowing configurable async event_turn delay for preemption tests."""

    def __init__(
        self,
        harness,
        audio_io: AudioIO,
        *,
        event_delay_s: float = 0.0,
        event_chunks: int = 3,
        **kwargs,
    ) -> None:
        super().__init__(harness, audio_io, **kwargs)
        self.event_delay_s = float(event_delay_s)
        self.event_chunks = int(event_chunks)
        self.spoken_order: list[str] = []

    async def driver_turn(self, audio_clip: bytes) -> Turn:
        turn = await super().driver_turn(audio_clip)
        if not turn.cancelled:
            self.spoken_order.append(f"driver:{turn.text_out}")
        return turn

    async def event_turn(self, event: EventRecord, *, respond: bool) -> Turn | None:
        if not respond:
            return await super().event_turn(event, respond=False)

        self._cancelled = False
        self._cancel_evt = asyncio.Event()
        total_pcm = synthesize_tone_pcm(90, sample_rate_hz=self._sample_rate_hz, freq_hz=520.0)
        played_pcm, was_cancelled = await self._stream_pcm(
            total_pcm,
            chunk_count=self.event_chunks,
            chunk_delay_s=self.event_delay_s,
        )
        turn = Turn(
            text_in=f"[event:{event.type}]",
            text_out=f"LLM event {event.type}",
            audio_out=played_pcm or None,
            cancelled=was_cancelled,
        )
        self.history.append(turn)
        self._cancel_evt = None
        if not was_cancelled:
            self.spoken_order.append(f"proactive:{event.type}")
        return turn


def _event(
    event_type: str,
    *,
    priority: int = 2,
    critical: bool = False,
    valid_until: float | None = None,
    lap: int = 5,
    payload: dict | None = None,
) -> EventRecord:
    return EventRecord(
        id=1,
        session_id=1,
        type=event_type,
        priority=priority,
        lap=lap,
        created_at=100.0,
        valid_until=valid_until,
        critical=critical,
        payload=payload or {},
    )


class CalloutLibraryTests(unittest.TestCase):
    def test_load_mono_stereo_wav_fallback_and_missing_listing(self) -> None:
        tone = synthesize_alert_tone()
        self.assertGreater(len(tone.pcm_bytes), 0)
        self.assertEqual(tone.channels, 1)

        with tempfile.TemporaryDirectory() as tmp:
            callout_dir = Path(tmp) / "callouts"
            callout_dir.mkdir()

            # Write mono yellow_flag.wav
            mono_pcm = synthesize_tone_pcm(90, sample_rate_hz=16000, freq_hz=700.0)
            save_wav(callout_dir / "yellow_flag.wav", mono_pcm, AudioFormat(16000, 1))

            # Write stereo alert_tone.wav and verify automatic mono downmix
            stereo_path = callout_dir / "alert_tone.wav"
            stereo_samples = np.array([[1000, 3000], [-1000, -3000]], dtype="<i2").tobytes()
            with wave.open(str(stereo_path), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(stereo_samples)

            loaded_stereo = load_wav_frame(stereo_path)
            self.assertEqual(loaded_stereo.channels, 1)
            decoded = np.frombuffer(loaded_stereo.pcm_bytes, dtype="<i2")
            self.assertEqual(decoded.tolist(), [2000, -2000])

            lib = CalloutLibrary(callout_dir)
            self.assertEqual(lib.get_clip("yellow_flag").pcm_bytes, mono_pcm)
            self.assertEqual(lib.get_alert_tone().pcm_bytes, loaded_stereo.pcm_bytes)
            # Fallback synthesis for missing event WAV
            self.assertGreater(len(lib.get_clip("low_fuel").pcm_bytes), 0)
            self.assertEqual(
                lib.describe_event(_event("yellow_flag", payload={"sector": 2})),
                "Yellow flag sector 2.",
            )
            missing = lib.missing_wav_files()
            self.assertNotIn("yellow_flag.wav", missing)
            self.assertNotIn("race_finished.wav", STANDARD_CALLOUT_FILES)
            self.assertEqual(len(FIXED_CALLOUT_EVENT_TYPES), 11)
            for req in STANDARD_CALLOUT_FILES:
                if req != "yellow_flag.wav":
                    self.assertIn(req, missing)

            # AudioConfig callouts_dir YAML parsing
            cfg_path = Path(tmp) / "cfg.yaml"
            cfg_path.write_text(
                f'voice:\n  audio:\n    callouts_dir: "{callout_dir.as_posix()}"\n',
                encoding="utf-8",
            )
            self.assertEqual(load_config(cfg_path).voice.audio.callouts_dir, callout_dir)


class TurnSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_priority_ordering_and_fixed_callout_preempts_proactive_llm(self) -> None:
        clock = FakeClock(100.0)
        with tempfile.TemporaryDirectory() as tmp:
            in_stream = _FakeAudioInputStream()
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=in_stream, output_stream=out_stream)

            with LocalHarness.from_db(Path(tmp) / "p1.db", clock=clock) as harness:
                backend = _RecordingBackend(
                    harness,
                    audio_io,
                    event_delay_s=0.04,
                    event_chunks=4,
                    scripted_turns=[ScriptedTurn(reply="Driver reply.", audio_duration_ms=60)],
                )
                spoken: list[str] = []
                scheduler = TurnScheduler(
                    backend=backend,
                    audio_io=audio_io,
                    clock=clock,
                    on_turn_complete=lambda t: spoken.append(t.text_out or ""),
                )
                await backend.start([], "sys")
                await scheduler.start()

                try:
                    # 1. Start slow proactive LLM turn, then preempt it with a fixed callout
                    proactive_fut = await scheduler.submit_proactive_turn(
                        _event("weather_change", valid_until=120.0)
                    )
                    await asyncio.sleep(0.02)
                    callout_fut = await scheduler.submit_fixed_callout(
                        _event("yellow_flag", critical=True, valid_until=120.0)
                    )
                    proactive_res = await proactive_fut
                    callout_res = await callout_fut
                    assert proactive_res is not None and callout_res is not None
                    self.assertTrue(proactive_res.cancelled)
                    self.assertFalse(callout_res.cancelled)
                    self.assertGreaterEqual(backend.cancel_count, 1)
                    self.assertGreaterEqual(out_stream.flush_count, 1)

                    # 2. Queue order while PTT is held then released: driver > critical callout > non-critical callout > proactive
                    await scheduler.on_ptt_press()
                    f_pro = await scheduler.submit_proactive_turn(_event("flashback", valid_until=120.0))
                    # Dropped immediately because PTT is held
                    self.assertIsNone(await f_pro)

                    spoken.clear()
                    f_noncrit = await scheduler.submit_fixed_callout(
                        _event("green_flag", critical=False, valid_until=120.0)
                    )
                    f_crit = await scheduler.submit_fixed_callout(
                        _event("red_flag", critical=True, valid_until=120.0)
                    )
                    self.assertEqual(scheduler.alert_tone_count, 1)
                    await scheduler.on_ptt_release()
                    f_driver = await scheduler.submit_driver_turn(b"clip")

                    await asyncio.gather(f_noncrit, f_crit, f_driver)
                    self.assertEqual(
                        spoken,
                        [
                            "Driver reply.",
                            "Red flag, red flag. Session stopped.",
                            "Green flag, track is clear.",
                        ],
                    )
                finally:
                    await scheduler.stop()
                    await backend.stop()

    async def test_critical_callout_interrupts_driver_while_non_critical_waits(self) -> None:
        clock = FakeClock(100.0)
        with tempfile.TemporaryDirectory() as tmp:
            audio_io = AudioIO(
                input_stream=_FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(Path(tmp) / "p2.db", clock=clock) as harness:
                backend = _RecordingBackend(
                    harness,
                    audio_io,
                    scripted_turns=[
                        ScriptedTurn(
                            reply="First answer.",
                            audio_duration_ms=100,
                            chunk_count=4,
                            chunk_delay_s=0.04,
                        ),
                        ScriptedTurn(
                            reply="Second answer.",
                            audio_duration_ms=100,
                            chunk_count=4,
                            chunk_delay_s=0.04,
                        ),
                    ],
                )
                spoken: list[str] = []
                scheduler = TurnScheduler(
                    backend=backend,
                    audio_io=audio_io,
                    clock=clock,
                    on_turn_complete=lambda t: spoken.append(t.text_out or ""),
                )
                await backend.start([], "sys")
                await scheduler.start()

                try:
                    # Non-critical callout MUST wait for active driver answer to finish
                    d1_fut = await scheduler.submit_driver_turn(b"q1")
                    await asyncio.sleep(0.02)
                    nc_fut = await scheduler.submit_fixed_callout(
                        _event("green_flag", critical=False, valid_until=120.0)
                    )
                    d1_res, nc_res = await asyncio.gather(d1_fut, nc_fut)
                    assert d1_res is not None and nc_res is not None
                    self.assertFalse(d1_res.cancelled)
                    self.assertFalse(nc_res.cancelled)
                    self.assertEqual(
                        spoken,
                        ["First answer.", "Green flag, track is clear."],
                    )

                    # Critical callout MUST interrupt active driver answer
                    spoken.clear()
                    d2_fut = await scheduler.submit_driver_turn(b"q2")
                    await asyncio.sleep(0.02)
                    c_fut = await scheduler.submit_fixed_callout(
                        _event("red_flag", critical=True, valid_until=120.0)
                    )
                    d2_res, c_res = await asyncio.gather(d2_fut, c_fut)
                    assert d2_res is not None and c_res is not None
                    self.assertTrue(d2_res.cancelled)
                    self.assertFalse(c_res.cancelled)
                    self.assertGreaterEqual(backend.cancel_count, 1)
                finally:
                    await scheduler.stop()
                    await backend.stop()

    async def test_ptt_press_requeues_unexpired_callout_and_drops_expired_items(self) -> None:
        clock = FakeClock(100.0)
        with tempfile.TemporaryDirectory() as tmp:
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(
                input_stream=_FakeAudioInputStream(),
                output_stream=out_stream,
            )
            with LocalHarness.from_db(Path(tmp) / "p3.db", clock=clock) as harness:
                backend = _RecordingBackend(
                    harness,
                    audio_io,
                    scripted_turns=[ScriptedTurn(reply="Box this lap.", audio_duration_ms=40)],
                )
                spoken: list[str] = []
                callouts = CalloutLibrary(
                    None,
                    clips={
                        "yellow_flag": AudioFrame(synthesize_tone_pcm(120), sample_rate_hz=16000),
                        "low_fuel": AudioFrame(synthesize_tone_pcm(120), sample_rate_hz=16000),
                        "safety_car": AudioFrame(synthesize_tone_pcm(120), sample_rate_hz=16000),
                    },
                )
                scheduler = TurnScheduler(
                    backend=backend,
                    audio_io=audio_io,
                    callouts=callouts,
                    clock=clock,
                    callout_chunk_ms=30,
                    callout_chunk_delay_s=0.04,
                    on_turn_complete=lambda t: spoken.append(t.text_out or ""),
                )
                await backend.start([], "sys")
                await scheduler.start()

                try:
                    # 1. Start fixed callout, press PTT mid-speech -> cancelled & re-queued because unexpired
                    f_yellow = await scheduler.submit_fixed_callout(
                        _event("yellow_flag", critical=True, valid_until=115.0)
                    )
                    await asyncio.sleep(0.02)
                    await scheduler.on_ptt_press()
                    self.assertEqual(scheduler.requeued_callout_count, 1)
                    self.assertEqual(scheduler.queued_count, 1)

                    await scheduler.on_ptt_release()
                    yellow_res = await f_yellow
                    assert yellow_res is not None
                    self.assertFalse(yellow_res.cancelled)
                    self.assertEqual(spoken[-1], "Yellow flag ahead, watch your speed.")

                    # 2. Press PTT mid-callout when event expires BEFORE release -> dropped cleanly
                    spoken.clear()
                    f_fuel = await scheduler.submit_fixed_callout(
                        _event("low_fuel", critical=True, valid_until=105.0)
                    )
                    await asyncio.sleep(0.02)
                    await scheduler.on_ptt_press()
                    clock.advance(10.0)  # now=110.0 > valid_until=105.0
                    await scheduler.on_ptt_release()
                    self.assertIsNone(await f_fuel)
                    self.assertGreaterEqual(scheduler.dropped_expired_count, 1)

                    # 3. Critical callout during PTT plays alert tone, then drops spoken callout if expired before release
                    tones_before = scheduler.alert_tone_count
                    await scheduler.on_ptt_press()
                    f_sc = await scheduler.submit_fixed_callout(
                        _event("safety_car", critical=True, valid_until=112.0)
                    )
                    self.assertEqual(scheduler.alert_tone_count, tones_before + 1)
                    clock.advance(5.0)  # now=115.0 > valid_until=112.0
                    await scheduler.on_ptt_release()
                    self.assertIsNone(await f_sc)
                    self.assertEqual(spoken, [])
                finally:
                    await scheduler.stop()
                    await backend.stop()

    async def test_agent_run_ptt_tap_and_callout_integration(self) -> None:
        clock = FakeClock(100.0)
        with tempfile.TemporaryDirectory() as tmp:
            kb = _FakeKeyboardBackend()
            in_stream = _FakeAudioInputStream()
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=in_stream, output_stream=out_stream)
            ptt = PushToTalk(
                PushToTalkConfig(
                    source="keyboard",
                    key_binding="F9",
                    min_clip_ms=200,
                    max_clip_ms=2000,
                    pre_roll_ms=20,
                    tail_pad_ms=20,
                ),
                audio_stream=in_stream,
                keyboard_backend=kb,
                poll_interval_s=0.005,
            )

            with LocalHarness.from_db(Path(tmp) / "p4.db", clock=clock) as harness:
                backend = _RecordingBackend(harness, audio_io)
                agent = RaceEngineerAgent(
                    harness=harness,
                    backend=backend,
                    audio_io=audio_io,
                    ptt=ptt,
                    clock=clock,
                )

                async def _drive_short_tap_then_callout() -> None:
                    await asyncio.sleep(0.02)
                    # Accidental 30ms tap (< min_clip_ms=200): sets ptt_held then discards clip
                    kb.press("F9")
                    await asyncio.sleep(0.03)
                    kb.release("F9")
                    await asyncio.sleep(0.05)
                    # Fixed callout submitted after accidental tap MUST play cleanly (ptt_held unlocked!)
                    res = await agent.on_fixed_callout(
                        _event("red_flag", critical=True, valid_until=120.0)
                    )
                    self.assertIsNotNone(res)
                    assert res is not None
                    self.assertEqual(res.text_out, "Red flag, red flag. Session stopped.")
                    await agent.stop()

                driver_task = asyncio.create_task(_drive_short_tap_then_callout())
                try:
                    await agent.run(duration_s=1.5, poll_interval_s=0.01)
                finally:
                    await driver_task

                self.assertEqual(
                    [t.text_out for t in agent.completed_turns],
                    ["Red flag, red flag. Session stopped."],
                )

    async def test_on_ptt_press_drops_queued_driver_turns(self) -> None:
        clock = FakeClock(100.0)
        with tempfile.TemporaryDirectory() as tmp:
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(
                input_stream=_FakeAudioInputStream(),
                output_stream=out_stream,
            )
            with LocalHarness.from_db(Path(tmp) / "p5.db", clock=clock) as harness:
                backend = _RecordingBackend(
                    harness,
                    audio_io,
                    scripted_turns=[ScriptedTurn(reply="Fresh reply.", audio_duration_ms=20)],
                )
                scheduler = TurnScheduler(
                    backend=backend,
                    audio_io=audio_io,
                    clock=clock,
                )
                await backend.start([], "sys")
                await scheduler.start()
                try:
                    # Hold PTT so submitted driver turn sits in queue, then re-press PTT -> stale turn dropped
                    await scheduler.on_ptt_press()
                    stale_fut = await scheduler.submit_driver_turn(b"\x01\x00" * 100)
                    self.assertEqual(scheduler.queued_count, 1)

                    await scheduler.on_ptt_press()
                    self.assertIsNone(await stale_fut)
                    self.assertEqual(scheduler.queued_count, 0)

                    await scheduler.on_ptt_release()
                    fresh_fut = await scheduler.submit_driver_turn(b"\x02\x00" * 100)
                    fresh_res = await fresh_fut
                    self.assertIsNotNone(fresh_res)
                    assert fresh_res is not None
                    self.assertEqual(fresh_res.text_out, "Fresh reply.")
                finally:
                    await scheduler.stop()
                    await backend.stop()


    async def test_a_failing_turn_fails_its_future_and_the_worker_keeps_going(self) -> None:
        class _FailsOnce(FakeVoiceBackend):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.failed = False

            async def text_turn(self, text: str):
                if not self.failed:
                    self.failed = True
                    raise RuntimeError("backend down")
                return await super().text_turn(text)

        clock = FakeClock(100.0)
        with tempfile.TemporaryDirectory() as tmp:
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=MemoryAudioOutputStream())
            with LocalHarness.from_db(Path(tmp) / "p5.db", clock=clock) as harness:
                backend = _FailsOnce(harness, audio_io)
                completed: list = []
                scheduler = TurnScheduler(backend=backend, audio_io=audio_io, clock=clock)
                scheduler.on_turn_complete = completed.append
                await backend.start([], "sys")
                await scheduler.start()
                try:
                    with self.assertRaisesRegex(RuntimeError, "backend down"):
                        await (await scheduler.submit_driver_text("first"))
                    self.assertEqual(completed, [])
                    second = await (await scheduler.submit_driver_text("second"))
                    assert second is not None
                    self.assertEqual(second.text_out, "Copy 'second'.")
                    self.assertEqual(completed, [second])
                finally:
                    await scheduler.stop()
                    await backend.stop()


if __name__ == "__main__":
    unittest.main()
