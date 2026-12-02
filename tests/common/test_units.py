"""common.units: the conversions every process shares."""

from __future__ import annotations

from racing.common.units import elapsed_ms, ms_to_s


def test_elapsed_ms_is_never_negative() -> None:
    assert elapsed_ms(10.0, 10.25) == 250.0
    assert elapsed_ms(10.0, 9.5) == 0.0  # the clock stepped back


def test_ms_to_s() -> None:
    assert ms_to_s(1500) == 1.5
