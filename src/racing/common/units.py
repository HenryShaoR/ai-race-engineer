"""Unit conversions and native sentinels shared by the game decoders."""

from __future__ import annotations

import math

# Canonical fuel is in kg; shared-memory games report litres. A fixed density is used for all.
FUEL_KG_PER_L = 0.75
KELVIN = 273.15
KPA_PER_PSI = 6.894757
INT32_MAX = 2**31 - 1
# Canonical corner order; every supported game orders its wheel arrays FL, FR, RL, RR.
CORNERS = ("fl", "fr", "rl", "rr")


def litres_to_kg(litres: float) -> float:
    return round(float(litres) * FUEL_KG_PER_L, 3)


def kpa_to_psi(kpa: float) -> float:
    return round(float(kpa) / KPA_PER_PSI, 2)


def kelvin_to_c(kelvin: float) -> float | None:
    """Kelvin to °C; 0 K (and anything below 1 K) means "no data"."""
    v = float(kelvin)
    return round(v - KELVIN, 1) if math.isfinite(v) and v > 1.0 else None


def seconds_to_ms(seconds: float) -> int | None:
    """Seconds to ms; zero, negative and non-finite values mean "no time"."""
    v = float(seconds)
    return int(round(v * 1000.0)) if math.isfinite(v) and v > 0.0 else None


def lap_ms(value: int) -> int | None:
    """An integer lap/sector time in ms, or None for the 0 / INT32_MAX "no time" sentinels."""
    v = int(value)
    return v if 0 < v < INT32_MAX else None


def cstr(raw: bytes) -> str:
    """Decode a NUL-terminated UTF-8 char array, trimmed."""
    return bytes(raw).split(b"\0", 1)[0].decode("utf-8", errors="replace").strip()
