"""Le Mans Ultimate: the rF2 family decoder plus LMU's own fields and pit states.

Sources (see ``LmuSpec.source``):
- ``builtin`` (default): LMU's built-in export, one ``LMU_Data`` block (Settings > Gameplay >
  Enable Plugins). It has no update counter, so ``ShmBuffer`` compares it by content and skips
  copies while the game's lock mapping ``LMU_SharedMemoryLockData`` reports busy (read only);
- ``rf2_plugin``: TheIronWolf's rF2 plugin installed in LMU. It copies the same game structs,
  so LMU's fields sit at the same offsets. Not yet verified against a live session.

LMU differences from rF2, from live probes:
- pit states: 0 none, 2 entering (held for a whole drive-through), 4 stopped / servicing,
  5 exiting; 1 and 3 were never seen (rF2 uses the header's 3 stopped, 4 exiting);
- ``mSessionTimeRemaining`` replaces rF2's ``mEndET - mCurrentET``;
- virtual energy (0-1) usually runs out before fuel for hybrid classes;
- penalty points are not exported, but track-limit steps are: points = steps / steps-per-point.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from racing.sampler.buffers.shm import ShmBlockSpec
from racing.sampler.decoders.field_map import FieldSpec
from racing.sampler.decoders.maps.rf2 import (
    RF2_BLOCK_NAMES,
    SCORING,
    TELEMETRY,
    Rf2FamilySpec,
    info_x,
    telem_x,
)
from racing.sampler.decoders.maps.rf2_structs import (
    LMU_BUILTIN_LAYOUT,
    RF2_PLUGIN_LAYOUT,
    Rf2Layout,
    Rf2View,
)

LMU_PIT_STATES: Mapping[int, str] = {0: "none", 2: "entering", 4: "stopped", 5: "exiting"}
LMU_DATA_CHANNEL = "data"
LMU_BLOCK_NAME = "LMU_Data"
LMU_LOCK_NAME = "LMU_SharedMemoryLockData"
LMU_SOURCES = ("builtin", "rf2_plugin")
LMU_MISSING_HINT = (
    "LMU_Data not found: enable Settings > Gameplay > Enable Plugins in LMU and restart it "
    "(docs/setup/le-mans-ultimate.md)"
)
LMU_PLUGIN_MISSING_HINT = (
    "rF2 Shared Memory Map Plugin not loaded in LMU: install it with "
    "racing-install-rf2-plugin --game lmu, or use sampler.lmu.source: builtin"
)


def _level(value: int, maximum: int) -> int | None:
    """A driver aid setting, or None when the car does not have that aid."""
    return int(value) if int(maximum) > 0 else None


def _energy_pct(tel: Any) -> float | None:
    v = float(tel.mVirtualEnergy)
    return round(v * 100.0, 2) if 0.0 < v <= 1.0 else None


@dataclass(frozen=True)
class LmuSpec(Rf2FamilySpec):
    game_id: str = "lmu"
    pit_states: Mapping[int, str] = field(default_factory=lambda: dict(LMU_PIT_STATES))
    source: str = "builtin"

    def __post_init__(self) -> None:
        if self.source not in LMU_SOURCES:
            raise ValueError(f"LMU source must be one of {LMU_SOURCES}, got {self.source!r}")

    def sources(self) -> dict[str, tuple[Rf2Layout, dict[str, str]]]:
        # The decoder accepts either source, so a recording from one replays with the other.
        return {
            "builtin": (LMU_BUILTIN_LAYOUT, {SCORING: LMU_DATA_CHANNEL, TELEMETRY: LMU_DATA_CHANNEL}),
            "rf2_plugin": (RF2_PLUGIN_LAYOUT, {SCORING: SCORING, TELEMETRY: TELEMETRY}),
        }

    def block_specs(self) -> dict[str, ShmBlockSpec]:
        if self.source == "rf2_plugin":
            return {
                name: ShmBlockSpec(spec.name, spec.size, 0, version_block=True, missing_hint=LMU_PLUGIN_MISSING_HINT)
                for name, spec in super().block_specs().items()
            }
        return {
            LMU_DATA_CHANNEL: ShmBlockSpec(
                LMU_BLOCK_NAME,
                LMU_BUILTIN_LAYOUT.scoring_size,
                counter_offset=None,
                guard_name=LMU_LOCK_NAME,
                reopen_when_unchanged=True,
                missing_hint=LMU_MISSING_HINT,
            )
        }

    def build_field_map(self) -> dict[str, FieldSpec]:
        m = super().build_field_map()
        m["session.session_time_left_s"] = FieldSpec(
            SCORING,
            info_x(lambda i: round(float(i.mSessionTimeRemaining), 1) if float(i.mSessionTimeRemaining) >= 0 else None),
            min_val=0.0,
        )
        m["own_car.tc_level"] = FieldSpec(TELEMETRY, telem_x(lambda t: _level(t.mTC, t.mTCMax)), min_val=0, max_val=50)
        m["own_car.abs_level"] = FieldSpec(TELEMETRY, telem_x(lambda t: _level(t.mABS, t.mABSMax)), min_val=0, max_val=50)
        m["own_car.engine_map"] = FieldSpec(
            TELEMETRY,
            telem_x(lambda t: f"{int(t.mMotorMap)}/{int(t.mMotorMapMax)}" if int(t.mMotorMapMax) > 0 else None),
        )
        m["fuel.virtual_energy_pct"] = FieldSpec(TELEMETRY, telem_x(_energy_pct), min_val=0.0, max_val=100.0)
        return m

    def track_limits(self, view: Rf2View) -> tuple[float, float | None] | None:
        tel = view.player_telemetry
        per_point = int(view.info.mTrackLimitsStepsPerPoint)
        if tel is None or per_point <= 0:
            return None
        per_penalty = int(view.info.mTrackLimitsStepsPerPenalty)
        return int(tel.mTrackLimitsSteps) / per_point, (per_penalty / per_point if per_penalty > 0 else None)

    def extras(self, view: Rf2View) -> dict[str, Any]:
        out = super().extras(view)
        tel = view.player_telemetry
        if tel is not None:
            steps = int(tel.mTrackLimitsSteps)
            per_point = int(view.info.mTrackLimitsStepsPerPoint)
            out.update(
                track_limits_steps=steps,
                track_limits_points=round(steps / per_point, 2) if per_point > 0 else None,
                track_limits_steps_per_penalty=int(view.info.mTrackLimitsStepsPerPenalty) or None,
                battery_soc_pct=round(float(tel.mSoC) * 100.0, 1),
            )
        return out


LMU_SPEC = LmuSpec()
LMU_PLUGIN_SPEC = LmuSpec(source="rf2_plugin")

__all__ = ["LMU_SPEC", "LMU_PLUGIN_SPEC", "LmuSpec", "RF2_BLOCK_NAMES"]
