"""AudioFormat converts between PCM byte counts and durations, both ways."""

from __future__ import annotations

from racing.app.agent.audio import AudioFormat


def test_bytes_and_milliseconds_round_trip() -> None:
    fmt = AudioFormat(sample_rate_hz=16000, channels=1, sample_width_bytes=2)  # 32000 bytes/s
    assert fmt.ms_to_bytes(100) == 3200
    assert fmt.bytes_to_ms(3200) == 100.0
    assert fmt.bytes_to_ms(fmt.ms_to_bytes(250)) == 250.0


def test_a_format_without_samples_lasts_nothing() -> None:
    assert AudioFormat(sample_rate_hz=0).bytes_to_ms(1000) == 0.0
