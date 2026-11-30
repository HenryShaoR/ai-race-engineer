"""CLI tool for Phase 3 V0 push-to-talk key/wheel binding, device listing, and clip capture."""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from racing.app.agent.audio.io import (
    AudioFormat,
    Win32WaveInStream,
    list_input_devices,
    save_wav,
)
from racing.app.agent.audio.keyboard import KeyboardBackend
from racing.app.agent.audio.meter import run_meter
from racing.app.agent.audio.player import list_output_devices
from racing.app.agent.audio.ptt import CapturedClip, PushToTalk, bind_push_to_talk_key
from racing.app.agent.audio.wheel import WheelBackend, Win32WheelBackend
from racing.common.config import load_app_config
from racing.common.process import install_graceful_shutdown


def _build_parser() -> argparse.ArgumentParser:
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

    test_p = sub.add_parser("test", help="Run a live push-to-talk capture loop")
    test_p.add_argument("--save-wav", type=Path, default=None, help="Save last captured clip to WAV")
    test_p.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="Run duration in seconds (0 = until Ctrl+C)",
    )
    return parser


def main(  # noqa: C901, PLR0915
    argv: list[str] | None = None,
    *,
    keyboard_backend: KeyboardBackend | None = None,
    wheel_backend: WheelBackend | None = None,
) -> int:
    install_graceful_shutdown()
    args = _build_parser().parse_args(argv)

    if args.command == "devices":
        wb = wheel_backend or Win32WheelBackend()
        wheels = [asdict(d) for d in wb.list_devices()]
        audio_inputs = [asdict(d) for d in list_input_devices()]
        audio_outputs = [asdict(d) for d in list_output_devices()]
        if args.json:
            print(
                json.dumps(
                    {
                        "wheels": wheels,
                        "audio_inputs": audio_inputs,
                        "audio_outputs": audio_outputs,
                    },
                    indent=2,
                )
            )
            return 0
        print(f"Racing wheels / controllers ({len(wheels)}):")
        for w in wheels:
            print(
                f"  [{w['device_index']}] {w['name']} "
                f"(guid={w['guid']}, usb={w['usb_id']}, buttons={w['num_buttons']})"
            )
        print(f"Audio input devices ({len(audio_inputs)}):")
        for a in audio_inputs:
            print(f"  [{a['index']}] {a['name']} (channels={a['channels']})")
        print(f"Audio output devices ({len(audio_outputs)}):")
        for a in audio_outputs:
            print(f"  [{a['index']}] {a['name']} (channels={a['channels']})")
        return 0

    if args.command == "meter":
        return _meter(args)

    if args.command == "bind":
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
        else:
            if result.kind == "keyboard":
                print(f"Bound keyboard key '{result.key_binding}' -> {result.config_path}")
            else:
                print(
                    f"Bound wheel '{result.wheel_device_name}' ({result.wheel_device}) "
                    f"button {result.wheel_button} -> {result.config_path}"
                )
        return 0

    if args.command == "test":
        cfg = load_app_config()
        ptt_cfg = cfg.voice.push_to_talk
        audio_cfg = cfg.voice.audio
        fmt = AudioFormat(sample_rate_hz=audio_cfg.sample_rate_hz, channels=audio_cfg.channels)
        stream = Win32WaveInStream(fmt, device=audio_cfg.input_device)

        if ptt_cfg.is_always_on:
            always_on_buf = bytearray()
            total_bytes = 0

            def on_audio(chunk: bytes) -> None:
                nonlocal total_bytes
                total_bytes += len(chunk)
                if args.save_wav is not None:
                    always_on_buf.extend(chunk)

            print(
                f"Always-on audio capture active (source=none, strategy={cfg.voice.strategy}). "
                "Press Ctrl+C to stop.",
                flush=True,
            )
            ptt = PushToTalk(
                ptt_cfg,
                audio_stream=stream,
                keyboard_backend=keyboard_backend,
                wheel_backend=wheel_backend,
                on_audio=on_audio,
            )
            start = time.monotonic()
            try:
                with ptt:
                    while True:
                        if args.duration > 0 and (time.monotonic() - start) >= args.duration:
                            break
                        time.sleep(0.05)
            except KeyboardInterrupt:
                pass
            duration_ms = (
                (total_bytes / fmt.bytes_per_second) * 1000.0
                if fmt.bytes_per_second > 0
                else 0.0
            )
            print(f"[Always-on] Captured {duration_ms:.0f}ms (bytes={total_bytes})", flush=True)
            if args.save_wav is not None and always_on_buf:
                saved = save_wav(args.save_wav, bytes(always_on_buf), fmt)
                print(f"[Always-on] Saved WAV to {saved}", flush=True)
            return 0

        def on_press(src: str) -> None:
            print(f"[PTT] Pressed ({src}) - recording...", flush=True)

        def on_release(clip: CapturedClip) -> None:
            print(
                f"[PTT] Captured {clip.duration_ms:.0f}ms "
                f"(held={clip.held_ms:.0f}ms, pre_roll={clip.pre_roll_ms:.0f}ms, "
                f"tail_pad={clip.tail_pad_ms:.0f}ms, bytes={len(clip.pcm_bytes)})",
                flush=True,
            )
            if args.save_wav is not None:
                saved = save_wav(args.save_wav, clip.pcm_bytes, fmt)
                print(f"[PTT] Saved WAV to {saved}", flush=True)

        print(
            f"Listening for PTT (source={ptt_cfg.source}, key={ptt_cfg.key_binding}, "
            f"wheel={ptt_cfg.wheel_device}:{ptt_cfg.wheel_button}). Press Ctrl+C to stop."
        )
        ptt = PushToTalk(
            ptt_cfg,
            audio_stream=stream,
            keyboard_backend=keyboard_backend,
            wheel_backend=wheel_backend,
            on_press=on_press,
            on_release=on_release,
        )
        start = time.monotonic()
        try:
            with ptt:
                while True:
                    if args.duration > 0 and (time.monotonic() - start) >= args.duration:
                        break
                    time.sleep(0.05)
        except KeyboardInterrupt:
            pass
        return 0

    return 1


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


if __name__ == "__main__":
    raise SystemExit(main())
