"""Phase 3 V0 tests: key/wheel PTT, bind helper, config updates, pre-roll, tail pad, and PCM."""

from __future__ import annotations

import ast
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import wave

import numpy as np

from racing.app.agent.audio import (
    AudioFormat,
    AudioInputStream,
    CapturedClip,
    KeyboardBackend,
    PreRollRingBuffer,
    PushToTalk,
    WheelBackend,
    WheelDeviceInfo,
    bind_push_to_talk_key,
    capture_next_input,
    key_name_to_vk,
    list_supported_keys,
    match_wheel_device,
    normalize_key_name,
    resample_pcm16_mono,
    save_wav,
    vk_to_key_name,
)
from racing.app.agent.audio.cli import _build_parser as ptt_build_parser, main as ptt_cli
from racing.common.config import CONFIG_PATH, PushToTalkConfig, load_config, update_ptt_config


class FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> None:
        self.now += delta_s


class FakeKeyboardBackend(KeyboardBackend):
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


class FakeWheelBackend(WheelBackend):
    def __init__(self, devices: list[WheelDeviceInfo] | None = None) -> None:
        self.devices: list[WheelDeviceInfo] = list(devices or [])
        self.held: dict[int, set[int]] = {}

    def list_devices(self) -> list[WheelDeviceInfo]:
        return list(self.devices)

    def pressed_buttons(self, device_index: int) -> set[int]:
        if all(d.device_index != device_index for d in self.devices):
            return set()
        return set(self.held.get(device_index, set()))


class FakeAudioInputStream(AudioInputStream):
    def __init__(self, fmt: AudioFormat = AudioFormat()) -> None:
        self.fmt = fmt
        self.started = False
        self.stopped = False
        self._pending = bytearray()

    def push_chunk(self, pcm: bytes) -> None:
        self._pending.extend(pcm)

    def start(self) -> None:
        self.started = True

    def read_available(self) -> bytes:
        data = bytes(self._pending)
        self._pending.clear()
        return data

    def stop(self) -> None:
        self.stopped = True


def _pcm_ms(fmt: AudioFormat, ms: int, fill_byte: int = 1) -> bytes:
    return bytes([fill_byte]) * fmt.ms_to_bytes(ms)


def _tone_dbfs(fmt: AudioFormat, ms: int, dbfs: float, *, freq_hz: float = 440.0) -> bytes:
    n_samples = max(1, int(round((ms / 1000.0) * fmt.sample_rate_hz)))
    rms = 10.0 ** (dbfs / 20.0)
    peak = min(32767.0, rms * (2.0 ** 0.5) * 32768.0)
    t = np.arange(n_samples, dtype=np.float32) / float(fmt.sample_rate_hz)
    return (np.sin(2.0 * np.pi * freq_hz * t) * peak).astype("<i2").tobytes()


class KeyMappingAndConfigTests(unittest.TestCase):
    def test_key_normalization_aliases_and_round_trip(self) -> None:
        self.assertEqual(normalize_key_name("f9"), "F9")
        self.assertEqual(normalize_key_name("rctrl"), "RIGHT_CTRL")
        self.assertEqual(normalize_key_name("esc"), "ESCAPE")
        self.assertEqual(normalize_key_name("-"), "MINUS")
        self.assertEqual(normalize_key_name("spacebar"), "SPACE")

        for name in ("F9", "SPACE", "RIGHT_CTRL", "MOUSE4", "A", "NUMPAD_5"):
            vk = key_name_to_vk(name)
            self.assertEqual(vk_to_key_name(vk), name)
        self.assertGreater(len(list_supported_keys()), 80)

        with self.assertRaises(ValueError):
            key_name_to_vk("NOT_A_REAL_KEY")

    def test_load_and_update_ptt_config_preserves_other_sections_yaml_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # YAML update preserving existing sections
            yaml_cfg = tmp_path / "voice.yaml"
            yaml_cfg.write_text(
                "log_level: debug\n"
                "db:\n"
                "  path: custom/race.db\n"
                "sampler:\n"
                "  game_id: f1_25\n"
                "  tick_hz: 25.0\n"
                "voice:\n"
                "  strategy: realtime\n"
                "  audio:\n"
                "    input_device: Headset Mic\n"
                "    duck_game_audio: true\n",
                encoding="utf-8",
            )
            update_ptt_config(
                yaml_cfg,
                key_binding="RIGHT_CTRL",
                wheel_device="Moza R9",
                wheel_button=14,
                source="both",
            )
            loaded_yaml = load_config(yaml_cfg)
            self.assertEqual(loaded_yaml.log_level, "DEBUG")
            self.assertEqual(loaded_yaml.db.path, Path("custom/race.db"))
            self.assertEqual(loaded_yaml.sampler.game_id, "f1_25")
            self.assertEqual(loaded_yaml.sampler.tick_hz, 25.0)
            self.assertEqual(loaded_yaml.voice.audio.input_device, "Headset Mic")
            self.assertTrue(loaded_yaml.voice.audio.duck_game_audio)
            self.assertEqual(loaded_yaml.voice.push_to_talk.key_binding, "RIGHT_CTRL")
            self.assertEqual(loaded_yaml.voice.push_to_talk.wheel_device, "Moza R9")
            self.assertEqual(loaded_yaml.voice.push_to_talk.wheel_button, 14)

            # YAML create from scratch + update
            fresh_yaml = tmp_path / "fresh.yml"
            update_ptt_config(fresh_yaml, key_binding="F10", source="keyboard")
            loaded_fresh = load_config(fresh_yaml)
            self.assertEqual(loaded_fresh.voice.push_to_talk.source, "keyboard")
            self.assertEqual(loaded_fresh.voice.push_to_talk.key_binding, "F10")

            # TOML rejected
            toml_cfg = tmp_path / "racing.toml"
            toml_cfg.write_text('[sampler]\ngame_id = "f1_25"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(toml_cfg)
            with self.assertRaises(ValueError):
                update_ptt_config(toml_cfg, key_binding="F10", source="keyboard")

    def test_invalid_ptt_config_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.yaml"
            bad.write_text("voice:\n  push_to_talk:\n    source: magic\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(bad)

            bad.write_text(
                "voice:\n  push_to_talk:\n    min_clip_ms: 500\n    max_clip_ms: 200\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_config(bad)

            bad.write_text("voice:\n  strategy: magic\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(bad)

            # source='none' (always-on) rejected for non-realtime strategy
            bad.write_text(
                "voice:\n  strategy: turn_based\n  push_to_talk:\n    source: none\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_config(bad)
            with self.assertRaises(ValueError):
                update_ptt_config(bad, source="none")

    def test_always_on_source_none_for_realtime_strategy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt_cfg = Path(tmp) / "realtime.yaml"
            rt_cfg.write_text(
                "voice:\n  strategy: realtime\n  push_to_talk:\n    source: none\n",
                encoding="utf-8",
            )
            loaded = load_config(rt_cfg)
            self.assertEqual(loaded.voice.strategy, "realtime")
            self.assertEqual(loaded.voice.push_to_talk.source, "none")
            self.assertTrue(loaded.voice.push_to_talk.is_always_on)

            # YAML `null` also normalizes to 'none'
            rt_cfg.write_text(
                "voice:\n  strategy: realtime\n  push_to_talk:\n    source: null\n",
                encoding="utf-8",
            )
            loaded_null = load_config(rt_cfg)
            self.assertEqual(loaded_null.voice.push_to_talk.source, "none")
            self.assertTrue(loaded_null.voice.push_to_talk.is_always_on)

            update_ptt_config(rt_cfg, source="none")
            self.assertEqual(load_config(rt_cfg).voice.push_to_talk.source, "none")


class BindHelperTests(unittest.TestCase):
    def test_capture_ignores_baseline_held_key_and_binds_fresh_keyboard_press(self) -> None:
        kb = FakeKeyboardBackend()
        kb.press("ENTER")  # e.g. user still holding Enter after launching CLI command
        clock = FakeClock()
        polls = 0

        def advance_sleep(dt: float) -> None:
            nonlocal polls
            clock.advance(dt)
            polls += 1
            if polls == 2:
                kb.release("ENTER")
            elif polls == 4:
                kb.press("F8")

        prompts: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ptt.yaml"
            res = bind_push_to_talk_key(
                cfg_path,
                target="keyboard",
                keyboard_backend=kb,
                on_prompt=prompts.append,
                clock=clock,
                sleep_fn=advance_sleep,
            )
            self.assertEqual(len(prompts), 1)
            self.assertEqual(res.kind, "keyboard")
            self.assertEqual(res.key_binding, "F8")
            self.assertEqual(res.config_path, cfg_path)

            loaded = load_config(cfg_path)
            self.assertEqual(loaded.voice.push_to_talk.key_binding, "F8")

    def test_bind_wheel_button_updates_yaml_and_timeout_raises(self) -> None:
        wheel = WheelDeviceInfo(
            device_index=2,
            name="Simagic Alpha Mini",
            guid="1234abcd-0000-0000-0000-504944564944",
            usb_id="VID_ABCD&PID_1234",
            num_buttons=24,
        )
        wb = FakeWheelBackend([wheel])
        clock = FakeClock()
        polls = 0

        def sleep_and_press(dt: float) -> None:
            nonlocal polls
            clock.advance(dt)
            polls += 1
            if polls == 3:
                wb.held[2] = {11}

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ptt.yaml"
            res = bind_push_to_talk_key(
                cfg_path,
                target="wheel",
                source="both",
                wheel_backend=wb,
                on_prompt=lambda _m: None,
                clock=clock,
                sleep_fn=sleep_and_press,
            )
            self.assertEqual(res.kind, "wheel")
            self.assertEqual(res.wheel_device, wheel.guid)
            self.assertEqual(res.wheel_button, 11)

            loaded = load_config(cfg_path)
            self.assertEqual(loaded.voice.push_to_talk.wheel_device, wheel.guid)
            self.assertEqual(loaded.voice.push_to_talk.wheel_button, 11)
            self.assertEqual(loaded.voice.push_to_talk.source, "both")

        # Timeout check
        kb_empty = FakeKeyboardBackend()
        t_clock = FakeClock()
        with self.assertRaises(TimeoutError):
            capture_next_input(
                target="keyboard",
                keyboard_backend=kb_empty,
                timeout_s=0.05,
                poll_interval_s=0.02,
                clock=t_clock,
                sleep_fn=t_clock.advance,
            )


class WheelMatchingAndPushToTalkTests(unittest.TestCase):
    def test_wheel_guid_and_name_matching_with_keyboard_fallback_and_reconnect(self) -> None:
        wheel_idx0 = WheelDeviceInfo(
            device_index=0,
            name="Fanatec ClubSport Wheel Base V2.5",
            guid="00040eb7-0000-0000-0000-504944564944",
            usb_id="VID_0EB7&PID_0004",
            num_buttons=22,
        )
        self.assertEqual(
            match_wheel_device([wheel_idx0], "{00040EB7-0000-0000-0000-504944564944}"),
            wheel_idx0,
        )
        self.assertEqual(match_wheel_device([wheel_idx0], "Fanatec"), wheel_idx0)

        kb = FakeKeyboardBackend()
        # Wheel starts disconnected!
        wb = FakeWheelBackend([])
        stream = FakeAudioInputStream()
        clock = FakeClock(initial=10.0)
        cfg = PushToTalkConfig(
            source="both",
            key_binding="F9",
            wheel_device="00040eb7-0000-0000-0000-504944564944",
            wheel_button=5,
            min_clip_ms=200,
            max_clip_ms=2000,
            pre_roll_ms=100,
            tail_pad_ms=100,
        )
        clips: list[CapturedClip] = []
        ptt = PushToTalk(
            cfg,
            audio_stream=stream,
            keyboard_backend=kb,
            wheel_backend=wb,
            on_release=clips.append,
            clock=clock,
        )

        # Fallback to keyboard while wheel is unplugged
        kb.press("F9")
        ptt.step(pcm_chunk=_pcm_ms(stream.fmt, 50, 2))
        clock.advance(0.25)
        ptt.step(pcm_chunk=_pcm_ms(stream.fmt, 250, 3))
        kb.release("F9")
        ptt.step(pcm_chunk=b"")
        clock.advance(0.11)
        clip_kb = ptt.step(pcm_chunk=_pcm_ms(stream.fmt, 110, 4))
        self.assertIsNotNone(clip_kb)
        assert clip_kb is not None
        self.assertEqual(clip_kb.trigger_source, "keyboard")

        # Now wheel reconnects at a different Windows device_index (3 instead of 0)
        wheel_idx3 = WheelDeviceInfo(
            device_index=3,
            name=wheel_idx0.name,
            guid=wheel_idx0.guid,
            usb_id=wheel_idx0.usb_id,
            num_buttons=22,
        )
        wb.devices = [wheel_idx3]
        wb.held[3] = {5}
        clock.advance(1.2)  # allow reprobe_interval_s to elapse
        ptt.step(pcm_chunk=_pcm_ms(stream.fmt, 50, 5))
        clock.advance(0.25)
        ptt.step(pcm_chunk=_pcm_ms(stream.fmt, 250, 6))
        wb.held[3] = set()
        ptt.step(pcm_chunk=b"")
        clock.advance(0.11)
        clip_wheel = ptt.step(pcm_chunk=_pcm_ms(stream.fmt, 110, 7))
        self.assertIsNotNone(clip_wheel)
        assert clip_wheel is not None
        self.assertEqual(clip_wheel.trigger_source, "wheel")
        self.assertEqual(len(clips), 2)

    def test_preroll_tail_pad_min_tap_drop_and_max_clip_cap(self) -> None:
        fmt = AudioFormat(sample_rate_hz=16000, channels=1, sample_width_bytes=2)
        ring = PreRollRingBuffer(fmt, pre_roll_ms=100)
        ring.push(_pcm_ms(fmt, 80, 1))
        ring.push(_pcm_ms(fmt, 80, 2))
        self.assertEqual(ring.buffered_bytes, fmt.ms_to_bytes(100))
        snap = ring.snapshot_and_clear()
        self.assertEqual(len(snap), fmt.ms_to_bytes(100))
        self.assertEqual(snap[-fmt.ms_to_bytes(80) :], _pcm_ms(fmt, 80, 2))
        self.assertEqual(ring.buffered_bytes, 0)

        kb = FakeKeyboardBackend()
        stream = FakeAudioInputStream(fmt)
        clock = FakeClock(initial=0.0)
        cfg = PushToTalkConfig(
            source="keyboard",
            key_binding="F9",
            min_clip_ms=200,
            max_clip_ms=600,
            pre_roll_ms=100,
            tail_pad_ms=100,
        )
        released: list[CapturedClip] = []
        ptt = PushToTalk(
            cfg,
            audio_stream=stream,
            keyboard_backend=kb,
            on_release=released.append,
            clock=clock,
        )

        # Idle audio stays in memory ring buffer only
        ptt.step(pcm_chunk=_pcm_ms(fmt, 250, 9))
        self.assertEqual(ptt.pre_roll_buffer.buffered_bytes, fmt.ms_to_bytes(100))
        self.assertEqual(released, [])

        # Accidental 50ms tap (< min_clip_ms=200) must be discarded
        kb.press("F9")
        ptt.step(pcm_chunk=_pcm_ms(fmt, 50, 10))
        clock.advance(0.05)
        kb.release("F9")
        ptt.step(pcm_chunk=b"")
        clock.advance(0.11)
        self.assertIsNone(ptt.step(pcm_chunk=_pcm_ms(fmt, 110, 11)))
        self.assertEqual(released, [])

        # Normal press with pre-roll (100ms) + held (250ms) + tail pad (100ms) = 450ms
        streamed: list[bytes] = []
        ptt._on_audio = streamed.append
        ptt.step(pcm_chunk=_pcm_ms(fmt, 100, 21))
        kb.press("F9")
        ptt.step(pcm_chunk=_pcm_ms(fmt, 50, 22))
        clock.advance(0.25)
        ptt.step(pcm_chunk=_pcm_ms(fmt, 200, 23))
        kb.release("F9")
        ptt.step(pcm_chunk=b"")
        clock.advance(0.10)
        clip = ptt.step(pcm_chunk=_pcm_ms(fmt, 100, 24))
        ptt._on_audio = None
        self.assertIsNotNone(clip)
        assert clip is not None
        self.assertAlmostEqual(clip.pre_roll_ms, 100.0, places=1)
        self.assertAlmostEqual(clip.held_ms, 250.0, places=1)
        self.assertAlmostEqual(clip.duration_ms, 450.0, places=1)
        self.assertTrue(clip.pcm_bytes.startswith(_pcm_ms(fmt, 100, 21)))
        self.assertTrue(clip.pcm_bytes.endswith(_pcm_ms(fmt, 100, 24)))
        self.assertEqual(b"".join(streamed), clip.pcm_bytes)

        # Long hold exceeding max_clip_ms (600ms) caps cleanly and doesn't re-trigger while held
        kb.press("F9")
        ptt.step(pcm_chunk=_pcm_ms(fmt, 100, 31))
        clock.advance(0.70)
        capped = ptt.step(pcm_chunk=_pcm_ms(fmt, 700, 32))
        self.assertIsNotNone(capped)
        assert capped is not None
        self.assertLessEqual(capped.duration_ms, 600.01)
        # Still held -> must not start a second clip

    def test_ptt_repress_during_tail_pad_continues_recording_seamlessly(self) -> None:
        fmt = AudioFormat(sample_rate_hz=16000, channels=1, sample_width_bytes=2)
        kb = FakeKeyboardBackend()
        stream = FakeAudioInputStream(fmt)
        clock = FakeClock(initial=10.0)
        cfg = PushToTalkConfig(
            source="keyboard",
            key_binding="F9",
            min_clip_ms=200,
            max_clip_ms=3000,
            pre_roll_ms=40,
            tail_pad_ms=200,
            silence_gate_enabled=False,
        )
        press_events: list[str] = []
        released: list[CapturedClip] = []
        ptt = PushToTalk(
            cfg,
            audio_stream=stream,
            keyboard_backend=kb,
            on_press=press_events.append,
            on_release=released.append,
            clock=clock,
        )

        # Hold 150ms, release into TAIL_PADDING for 80ms, then re-press BEFORE 200ms elapses
        kb.press("F9")
        self.assertIsNone(ptt.step(pcm_chunk=_pcm_ms(fmt, 100, 10)))
        clock.advance(0.15)
        kb.release("F9")
        self.assertIsNone(ptt.step(pcm_chunk=_pcm_ms(fmt, 50, 11)))
        self.assertEqual(released, [])

        clock.advance(0.08)
        kb.press("F9")
        self.assertIsNone(ptt.step(pcm_chunk=_pcm_ms(fmt, 80, 12)))
        self.assertTrue(ptt.is_recording)
        self.assertEqual(len(press_events), 2)
        self.assertEqual(released, [])

        # Continue holding 200ms then release and complete full 200ms tail pad
        clock.advance(0.20)
        kb.release("F9")
        self.assertIsNone(ptt.step(pcm_chunk=_pcm_ms(fmt, 200, 13)))
        clock.advance(0.21)
        final_clip = ptt.step(pcm_chunk=_pcm_ms(fmt, 210, 14))
        self.assertIsNotNone(final_clip)
        self.assertEqual(len(released), 1)
        self.assertTrue(ptt.is_recording is False)
        assert final_clip is not None
        self.assertIn(_pcm_ms(fmt, 80, 12), final_clip.pcm_bytes)
        self.assertIn(_pcm_ms(fmt, 200, 13), final_clip.pcm_bytes)

    def test_adaptive_silence_gate_drops_empty_clips_and_respects_upper_bound(self) -> None:
        fmt = AudioFormat(sample_rate_hz=16000, channels=1, sample_width_bytes=2)
        kb = FakeKeyboardBackend()
        stream = FakeAudioInputStream(fmt)
        clock = FakeClock(initial=10.0)
        cfg = PushToTalkConfig(
            source="keyboard",
            key_binding="F9",
            min_clip_ms=100,
            max_clip_ms=2000,
            pre_roll_ms=40,
            tail_pad_ms=40,
            silence_gate_enabled=True,
            min_rms_dbfs=-45.0,
            min_snr_db=4.5,
            max_gate_dbfs=-26.0,
            min_speech_ms=40,
        )
        captured: list[CapturedClip] = []
        ptt = PushToTalk(
            cfg,
            audio_stream=stream,
            keyboard_backend=kb,
            on_release=captured.append,
            clock=clock,
        )

        # 1. Dead silence clip is dropped
        kb.press("F9")
        ptt.step(pcm_chunk=b"\x00" * fmt.ms_to_bytes(60))
        clock.advance(0.15)
        ptt.step(pcm_chunk=b"\x00" * fmt.ms_to_bytes(100))
        kb.release("F9")
        ptt.step(pcm_chunk=b"")
        clock.advance(0.05)
        self.assertIsNone(ptt.step(pcm_chunk=b"\x00" * fmt.ms_to_bytes(40)))
        self.assertEqual(captured, [])

        # 2. Steady moderate ambient noise (-40 dBFS idle + held) raises adaptive threshold -> dropped
        for _ in range(12):
            ptt.step(pcm_chunk=_tone_dbfs(fmt, 20, -40.0))
        self.assertIsNotNone(ptt.ambient_dbfs)
        kb.press("F9")
        ptt.step(pcm_chunk=_tone_dbfs(fmt, 60, -40.0))
        clock.advance(0.15)
        ptt.step(pcm_chunk=_tone_dbfs(fmt, 100, -40.0))
        kb.release("F9")
        ptt.step(pcm_chunk=b"")
        clock.advance(0.05)
        self.assertIsNone(ptt.step(pcm_chunk=_tone_dbfs(fmt, 40, -40.0)))
        self.assertEqual(captured, [])

        # 3. Real speech (-18 dBFS) well above ambient noise (-40 dBFS) -> accepted
        kb.press("F9")
        ptt.step(pcm_chunk=_tone_dbfs(fmt, 60, -18.0))
        clock.advance(0.15)
        ptt.step(pcm_chunk=_tone_dbfs(fmt, 100, -18.0))
        kb.release("F9")
        ptt.step(pcm_chunk=b"")
        clock.advance(0.05)
        clip_ok = ptt.step(pcm_chunk=_tone_dbfs(fmt, 40, -40.0))
        self.assertIsNotNone(clip_ok)
        self.assertEqual(len(captured), 1)

        # 4. Very loud cockpit ambient (-20 dBFS): max_gate_dbfs (-26 dBFS) cap preserves voice (-22 dBFS)
        for _ in range(40):
            ptt.step(pcm_chunk=_tone_dbfs(fmt, 20, -20.0))
        assert ptt.ambient_dbfs is not None
        self.assertGreater(ptt.ambient_dbfs, -26.0)
        kb.press("F9")
        ptt.step(pcm_chunk=_tone_dbfs(fmt, 60, -22.0))
        clock.advance(0.15)
        ptt.step(pcm_chunk=_tone_dbfs(fmt, 100, -22.0))
        kb.release("F9")
        ptt.step(pcm_chunk=b"")
        clock.advance(0.05)
        clip_loud = ptt.step(pcm_chunk=_tone_dbfs(fmt, 40, -20.0))
        self.assertIsNotNone(clip_loud)
        self.assertEqual(len(captured), 2)

        # 5. Disabling the gate lets dead silence through
        ptt_off = PushToTalk(
            PushToTalkConfig(
                source="keyboard",
                key_binding="F9",
                min_clip_ms=100,
                pre_roll_ms=20,
                tail_pad_ms=20,
                silence_gate_enabled=False,
            ),
            audio_stream=stream,
            keyboard_backend=kb,
            clock=clock,
        )
        kb.press("F9")
        ptt_off.step(pcm_chunk=b"\x00" * fmt.ms_to_bytes(40))
        clock.advance(0.15)
        ptt_off.step(pcm_chunk=b"\x00" * fmt.ms_to_bytes(100))
        kb.release("F9")
        ptt_off.step(pcm_chunk=b"")
        clock.advance(0.03)
        self.assertIsNotNone(ptt_off.step(pcm_chunk=b"\x00" * fmt.ms_to_bytes(20)))

        # 6. Invalid gate config fails validation
        with tempfile.TemporaryDirectory() as tmp:
            bad_cfg = Path(tmp) / "bad_gate.yaml"
            bad_cfg.write_text(
                "voice:\n  push_to_talk:\n    min_rms_dbfs: -20.0\n    max_gate_dbfs: -30.0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_config(bad_cfg)
            bad_cfg.write_text(
                "voice:\n  push_to_talk:\n    min_snr_db: -1.0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_config(bad_cfg)
        clock.advance(0.10)
        self.assertIsNone(ptt.step(pcm_chunk=_pcm_ms(fmt, 100, 33)))
        self.assertFalse(ptt.is_recording)
        kb.release("F9")
        ptt.step(pcm_chunk=b"")

    def test_always_on_source_none_streams_without_triggers_or_clip_cap(self) -> None:
        class FailingKeyboardBackend(KeyboardBackend):
            def is_key_down(self, vk: int) -> bool:
                raise AssertionError("Keyboard trigger must not be polled when source='none'")

            def pressed_vks(self) -> set[int]:
                raise AssertionError("Keyboard backend must not be polled when source='none'")

        class FailingWheelBackend(WheelBackend):
            def list_devices(self) -> list[WheelDeviceInfo]:
                raise AssertionError("Wheel backend must not be polled when source='none'")

            def pressed_buttons(self, device_index: int) -> set[int]:
                raise AssertionError("Wheel backend must not be polled when source='none'")

        fmt = AudioFormat(sample_rate_hz=16000, channels=1, sample_width_bytes=2)
        stream = FakeAudioInputStream(fmt)
        clock = FakeClock(initial=0.0)
        cfg = PushToTalkConfig(
            source="none",
            wheel_device="some-guid",
            wheel_button=1,
            max_clip_ms=200,
        )
        chunks: list[bytes] = []
        presses: list[str] = []
        clips: list[CapturedClip] = []
        ptt = PushToTalk(
            cfg,
            audio_stream=stream,
            keyboard_backend=FailingKeyboardBackend(),
            wheel_backend=FailingWheelBackend(),
            on_press=presses.append,
            on_release=clips.append,
            on_audio=chunks.append,
            clock=clock,
        )

        self.assertTrue(ptt.is_always_on)
        self.assertTrue(ptt.is_recording)

        c1 = _pcm_ms(fmt, 150, 1)
        c2 = _pcm_ms(fmt, 150, 2)
        c3 = _pcm_ms(fmt, 100, 3)
        self.assertIsNone(ptt.step(pcm_chunk=c1))
        clock.advance(0.15)
        self.assertIsNone(ptt.step(pcm_chunk=c2))
        clock.advance(0.15)
        self.assertIsNone(ptt.step(pcm_chunk=c3))

        self.assertEqual(b"".join(chunks), c1 + c2 + c3)
        self.assertEqual(presses, [])
        self.assertEqual(clips, [])
        self.assertEqual(ptt.pre_roll_buffer.buffered_bytes, 0)

        ptt.stop()
        self.assertFalse(ptt.is_recording)
        self.assertTrue(stream.stopped)

    def test_pcm_resample_and_save_wav(self) -> None:
        t = np.arange(1600, dtype=np.float32) / 16000.0
        tone = (np.sin(2.0 * np.pi * 440.0 * t) * 12000.0).astype("<i2").tobytes()
        upsampled = resample_pcm16_mono(tone, 16000, 24000)
        self.assertEqual(len(upsampled), 2400 * 2)
        self.assertEqual(resample_pcm16_mono(tone, 16000, 16000), tone)

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = save_wav(Path(tmp) / "clip.wav", tone, AudioFormat(16000, 1, 2))
            with wave.open(str(wav_path), "rb") as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getframerate(), 16000)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getnframes(), 1600)


class CliAndBoundaryTests(unittest.TestCase):
    def test_ptt_cli_devices_and_bind(self) -> None:
        self.assertEqual(CONFIG_PATH, Path("config.yaml"))
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                ptt_build_parser().parse_args(["bind", "--config", "x.yaml"])
            with self.assertRaises(SystemExit):
                ptt_build_parser().parse_args(["test", "--config", "x.yaml"])

        wb = FakeWheelBackend(
            [
                WheelDeviceInfo(
                    device_index=1,
                    name="Logitech G29",
                    guid="c24f046d-0000-0000-0000-504944564944",
                    usb_id="VID_046D&PID_C24F",
                    num_buttons=25,
                )
            ]
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = ptt_cli(["devices", "--json"], wheel_backend=wb)
        self.assertEqual(rc, 0)
        devs = json.loads(stdout.getvalue())
        self.assertEqual(devs["wheels"][0]["name"], "Logitech G29")

        class DelayedPressKeyboard(FakeKeyboardBackend):
            def __init__(self) -> None:
                super().__init__()
                self._calls = 0

            def pressed_vks(self) -> set[int]:
                self._calls += 1
                if self._calls == 2:
                    self.press("F7")
                return super().pressed_vks()

        kb = DelayedPressKeyboard()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "voice.yaml"
            stdout = io.StringIO()
            with mock.patch("racing.common.config.CONFIG_PATH", cfg):
                with contextlib.redirect_stdout(stdout):
                    rc = ptt_cli(
                        ["bind", "--target", "keyboard", "--json"],
                        keyboard_backend=kb,
                    )
            self.assertEqual(rc, 0)
            bound = json.loads(stdout.getvalue())
            self.assertEqual(bound["key_binding"], "F7")
            self.assertEqual(load_config(cfg).voice.push_to_talk.key_binding, "F7")

    def test_agent_package_boundary_rule(self) -> None:
        agent_dir = Path(__file__).resolve().parents[1] / "src" / "racing" / "app" / "agent"
        for py_file in agent_dir.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name.startswith("racing.sampler"),
                            f"Forbidden sampler import in {py_file}: {alias.name}",
                        )
                        self.assertFalse(
                            alias.name.startswith("racing.app.harness."),
                            f"Agent must import Harness interface only in {py_file}: {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(
                        node.module.startswith("racing.sampler"),
                        f"Forbidden sampler import in {py_file}: {node.module}",
                    )
                    self.assertFalse(
                        node.module.startswith("racing.app.harness."),
                        f"Agent must import Harness interface only in {py_file}: {node.module}",
                    )


if __name__ == "__main__":
    unittest.main()
