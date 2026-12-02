"""``racing-ptt``: push-to-talk setup and audio checks, one function per subcommand.

- ``devices``: list wheels and audio devices;
- ``bind``: press a key or wheel button and save it to config.yaml;
- ``meter``: print the microphone level ten times a second;
- ``callouts``: list the fixed callouts (and whether each has a recorded WAV);
- ``play-callout TYPE``: play one through the configured output device;
- ``test``: run a live push-to-talk capture loop.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from racing.app.agent.audio.callouts import CALLOUT_CLIPS, DEFAULT_CALLOUT_PHRASES, CalloutLibrary, callout_event
from racing.app.agent.audio.io import (
    AudioFormat,
    Win32WaveInStream,
    list_input_devices,
    save_wav,
)
from racing.app.agent.audio.keyboard import KeyboardBackend
from racing.app.agent.audio.meter import run_meter
from racing.app.agent.audio.player import AudioOutputStream, AudioPlayer, Win32WaveOutStream, list_output_devices
from racing.app.agent.audio.ptt import CapturedClip, PushToTalk, bind_push_to_talk_key
from racing.app.agent.audio.wheel import WheelBackend, Win32WheelBackend
from racing.common.config import BindTarget, load_app_config
from racing.common.process import install_graceful_shutdown

PLAYBACK_GRACE_S = 1.0  # waited past the clip's own length for the device to finish


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI Race Engineer Push-to-Talk setup and V0 verification CLI."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    bind_p = sub.add_parser("bind", help="Press a key or wheel button and save it to config.yaml")
    bind_p.add_argument(
        "--target",
        default="keyboard",
        choices=["keyboard", "wheel", "any"],
        help="Which input type to capture",
    )
    bind_p.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Seconds to wait for a key or wheel button press",
    )
    bind_p.add_argument("--json", action="store_true", help="Output result as JSON")

    dev_p = sub.add_parser("devices", help="List detected racing wheels and audio input devices")
    dev_p.add_argument("--json", action="store_true", help="Output device list as JSON")

    meter_p = sub.add_parser("meter", help="Print the microphone level ten times a second")
    meter_p.add_argument("--json", action="store_true", help="One JSON object per line")
    meter_p.add_argument("--duration", type=float, default=0.0, help="Run duration in seconds (0 = until Ctrl+C)")

    callouts_p = sub.add_parser("callouts", help="List the fixed callouts and whether each has a recorded WAV")
    callouts_p.add_argument("--json", action="store_true", help="Output the list as JSON")

    play_p = sub.add_parser("play-callout", help="Play one fixed callout through the output device")
    play_p.add_argument("clip", help="The callout's clip name, e.g. yellow_flag (see 'callouts')")
    play_p.add_argument("--json", action="store_true", help="Output the result as JSON")

    test_p = sub.add_parser("test", help="Run a live push-to-talk capture loop")
    test_p.add_argument("--save-wav", type=Path, default=None, help="Save last captured clip to WAV")
    test_p.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="Run duration in seconds (0 = until Ctrl+C)",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    keyboard_backend: KeyboardBackend | None = None,
    wheel_backend: WheelBackend | None = None,
    output_stream: AudioOutputStream | None = None,
) -> int:
    install_graceful_shutdown()
    args = build_parser().parse_args(argv)
    commands: dict[str, Callable[[], int]] = {
        "devices": lambda: _devices(args, wheel_backend),
        "bind": lambda: _bind(args, keyboard_backend, wheel_backend),
        "meter": lambda: _meter(args),
        "callouts": lambda: _callouts(args),
        "play-callout": lambda: _play_callout(args, output_stream),
        "test": lambda: _test(args, keyboard_backend, wheel_backend),
    }
    return commands[args.command]()


# ---------------------------------------------------------------------------- devices


def _devices(args: argparse.Namespace, wheel_backend: WheelBackend | None) -> int:
    wb = wheel_backend or Win32WheelBackend()
    wheels = [asdict(d) for d in wb.list_devices()]
    audio_inputs = [asdict(d) for d in list_input_devices()]
    audio_outputs = [asdict(d) for d in list_output_devices()]
    if args.json:
        print(json.dumps({"wheels": wheels, "audio_inputs": audio_inputs, "audio_outputs": audio_outputs}, indent=2))
        return 0
    print(f"Racing wheels / controllers ({len(wheels)}):")
    for w in wheels:
        print(f"  [{w['device_index']}] {w['name']} (guid={w['guid']}, usb={w['usb_id']}, buttons={w['num_buttons']})")
    print(f"Audio input devices ({len(audio_inputs)}):")
    for a in audio_inputs:
        print(f"  [{a['index']}] {a['name']} (channels={a['channels']})")
    print(f"Audio output devices ({len(audio_outputs)}):")
    for a in audio_outputs:
        print(f"  [{a['index']}] {a['name']} (channels={a['channels']})")
    return 0


# ---------------------------------------------------------------------------- bind


def _bind(args: argparse.Namespace, keyboard_backend: KeyboardBackend | None,
          wheel_backend: WheelBackend | None) -> int:
    try:
        result = bind_push_to_talk_key(
            target=args.target,
            timeout_s=args.timeout,
            keyboard_backend=keyboard_backend,
            wheel_backend=wheel_backend,
            on_prompt=(lambda _msg: None) if args.json else print,
        )
    except (TimeoutError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        payload = asdict(result)
        payload["config_path"] = str(result.config_path) if result.config_path else None
        print(json.dumps(payload, indent=2))
    elif result.kind is BindTarget.KEYBOARD:
        print(f"Bound keyboard key '{result.key_binding}' -> {result.config_path}")
    else:
        print(f"Bound wheel '{result.wheel_device_name}' ({result.wheel_device}) "
              f"button {result.wheel_button} -> {result.config_path}")
    return 0


# ---------------------------------------------------------------------------- meter


def _meter(args: argparse.Namespace) -> int:
    cfg = load_app_config()
    audio, ptt = cfg.voice.audio, cfg.voice.push_to_talk
    stream = Win32WaveInStream(AudioFormat(sample_rate_hz=audio.sample_rate_hz, channels=audio.channels),
                               device=audio.input_device)
    out = sys.stdout if args.json else _HumanReadable(sys.stdout)
    try:
        run_meter(stream, min_rms_dbfs=ptt.min_rms_dbfs, max_gate_dbfs=ptt.max_gate_dbfs, out=out,
                  duration_s=args.duration)
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


class _HumanReadable:
    """Shows the meter's JSON lines as one updating text line."""

    def __init__(self, out) -> None:
        self._out = out

    def write(self, line: str) -> None:
        r = json.loads(line)
        level = r["level_dbfs"] if r["level_dbfs"] is not None else -120.0
        bar = "#" * max(0, int((level + 80) / 2))
        self._out.write(f"\r{level:7.1f} dBFS  noise {r['ambient_dbfs']} dBFS  {bar:<40}")

    def flush(self) -> None:
        self._out.flush()


# ---------------------------------------------------------------------------- callouts


def callout_list(library: CalloutLibrary) -> list[dict[str, Any]]:
    """Every callout clip: its name, the event it announces, the phrase it says, and whether its WAV is
    recorded."""
    missing = set(library.missing_wav_files())
    return [
        {"clip": c, "event_type": CALLOUT_CLIPS[c][0], "phrase": DEFAULT_CALLOUT_PHRASES.get(c),
         "recorded": f"{c}.wav" not in missing}
        for c in sorted(CALLOUT_CLIPS)
    ]


def _callouts(args: argparse.Namespace) -> int:
    items = callout_list(CalloutLibrary(load_app_config().voice.audio.callouts_dir))
    if args.json:
        print(json.dumps({"items": items}, indent=2))
        return 0
    for item in items:
        print(f"  {item['clip']:<28} {'WAV' if item['recorded'] else 'tone'}  {item['phrase'] or ''}")
    return 0


def _play_callout(args: argparse.Namespace, output_stream: AudioOutputStream | None) -> int:
    if args.clip not in CALLOUT_CLIPS:
        print(f"Error: No callout clip '{args.clip}' (see 'racing-ptt callouts')", file=sys.stderr)
        return 1
    cfg = load_app_config()
    library = CalloutLibrary(cfg.voice.audio.callouts_dir)
    clip = library.clip_for_event(callout_event(args.clip, created_at=time.time()))
    stream = output_stream or Win32WaveOutStream(AudioFormat(sample_rate_hz=clip.sample_rate_hz, channels=clip.channels),
                                                 device=cfg.voice.audio.output_device)
    try:
        player = AudioPlayer(stream)
        player.start()
        player.play(clip)
        deadline = time.monotonic() + clip.duration_ms / 1000.0 + PLAYBACK_GRACE_S
        while stream.is_playing and time.monotonic() < deadline:
            time.sleep(0.05)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        stream.stop()  # always release the device (an open waveOut handle crashes the interpreter at exit)
    result = {"clip": args.clip, "duration_ms": round(clip.duration_ms),
              "recorded": f"{args.clip}.wav" not in library.missing_wav_files()}
    print(json.dumps(result) if args.json else f"Played {args.clip} ({result['duration_ms']} ms)")
    return 0


# ---------------------------------------------------------------------------- test


def _run_until(duration_s: float, ptt: PushToTalk) -> None:
    start = time.monotonic()
    try:
        with ptt:
            while duration_s <= 0 or (time.monotonic() - start) < duration_s:
                time.sleep(0.05)
    except KeyboardInterrupt:
        pass


def _test(args: argparse.Namespace, keyboard_backend: KeyboardBackend | None,
          wheel_backend: WheelBackend | None) -> int:
    cfg = load_app_config()
    ptt_cfg, audio_cfg = cfg.voice.push_to_talk, cfg.voice.audio
    fmt = AudioFormat(sample_rate_hz=audio_cfg.sample_rate_hz, channels=audio_cfg.channels)
    stream = Win32WaveInStream(fmt, device=audio_cfg.input_device)
    if ptt_cfg.is_always_on:
        return _test_always_on(args, cfg, stream, fmt, keyboard_backend, wheel_backend)

    def on_press(src: str) -> None:
        print(f"[PTT] Pressed ({src}) - recording...", flush=True)

    def on_release(clip: CapturedClip) -> None:
        print(
            f"[PTT] Captured {clip.duration_ms:.0f}ms (held={clip.held_ms:.0f}ms, pre_roll={clip.pre_roll_ms:.0f}ms, "
            f"tail_pad={clip.tail_pad_ms:.0f}ms, bytes={len(clip.pcm_bytes)})",
            flush=True,
        )
        if args.save_wav is not None:
            print(f"[PTT] Saved WAV to {save_wav(args.save_wav, clip.pcm_bytes, fmt)}", flush=True)

    print(f"Listening for PTT (source={ptt_cfg.source}, key={ptt_cfg.key_binding}, "
          f"wheel={ptt_cfg.wheel_device}:{ptt_cfg.wheel_button}). Press Ctrl+C to stop.")
    _run_until(args.duration, PushToTalk(ptt_cfg, audio_stream=stream, keyboard_backend=keyboard_backend,
                                         wheel_backend=wheel_backend, on_press=on_press, on_release=on_release))
    return 0


def _test_always_on(args: argparse.Namespace, cfg: Any, stream: Win32WaveInStream, fmt: AudioFormat,
                    keyboard_backend: KeyboardBackend | None, wheel_backend: WheelBackend | None) -> int:
    captured = bytearray()
    total = 0

    def on_audio(chunk: bytes) -> None:
        nonlocal total
        total += len(chunk)
        if args.save_wav is not None:
            captured.extend(chunk)

    print(f"Always-on audio capture active (source=none, strategy={cfg.voice.strategy}). Press Ctrl+C to stop.",
          flush=True)
    _run_until(args.duration, PushToTalk(cfg.voice.push_to_talk, audio_stream=stream, keyboard_backend=keyboard_backend,
                                         wheel_backend=wheel_backend, on_audio=on_audio))
    duration_ms = (total / fmt.bytes_per_second) * 1000.0 if fmt.bytes_per_second > 0 else 0.0
    print(f"[Always-on] Captured {duration_ms:.0f}ms (bytes={total})", flush=True)
    if args.save_wav is not None and captured:
        print(f"[Always-on] Saved WAV to {save_wav(args.save_wav, bytes(captured), fmt)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
