"""EA Sports F1 26 Season Pack UDP specification extending F1 25."""

from __future__ import annotations

import struct
from typing import Any, Callable

from racing.common.canonical import CanonicalFrame, NativeCode, OwnCarState
from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.decoders.maps.f1_25 import F125Spec

PACKET_CAR_TELEMETRY_2 = 16

MAX_ACTIVE_AERO_ZONES = 8
MAX_DRS_ZONES = 4

_ACTIVE_AERO_ZONE_STRUCT = struct.Struct("<ff")  # 8 bytes
_DRS_ZONE_STRUCT = struct.Struct("<ff")  # 8 bytes
_CAR_TELEMETRY_2_STRUCT = struct.Struct("<BBHBBHBB")  # 10 bytes per car


class F126Spec(F125Spec):
    """F1 26 UDP specification extending F1 25 with 24 cars, widened IDs, and Packet 16."""

    game_id: str = "f1_26"
    packet_format: int = 2026
    game_year: int = 26
    max_cars: int = 24

    # ParticipantData: 60 bytes (driverId, networkId, teamId widened from uint8 to uint16)
    participant_struct: struct.Struct = struct.Struct("<BHHHBBB32sBBHBB12s")
    # CarTelemetryData: 59 bytes (m_engineTemperature narrowed from uint16 to uint8)
    car_telemetry_struct: struct.Struct = struct.Struct("<HfffBbHBBH4H4B4BB4f4B")
    # CarStatusData: 59 bytes (adds float m_ersHarvestLimitPerLap)
    car_status_struct: struct.Struct = struct.Struct("<BBBBBfffHHBBHBBBbfffBffffB")
    car_telemetry2_struct: struct.Struct = _CAR_TELEMETRY_2_STRUCT

    ers_modes: dict[int, str] = {
        0: "none",
        1: "medium",
        2: "hotlap",
        3: "boost",
    }
    ers_deployed_field_index: int = 24
    ers_harvest_limit_field_index: int | None = 23

    event_codes: dict[str, NativeCode] = {
        **F125Spec.event_codes,
        "PMEN": NativeCode.PARTIAL_STRAIGHT_MODE_STARTED,
        "PMDI": NativeCode.PARTIAL_STRAIGHT_MODE_ENDED,
        "OVEN": NativeCode.OVERTAKE_MODE_ENABLED,
        "OVDI": NativeCode.OVERTAKE_MODE_DISABLED,
    }

    packet_channels: dict[int, tuple[str, bool]] = {
        **F125Spec.packet_channels,
        PACKET_CAR_TELEMETRY_2: ("f1.car_telemetry_2", False),
    }

    def parse_car_telemetry2_packet(self, payload: bytes) -> dict[str, Any]:
        hdr, cars = self._parse_car_array(payload, self.car_telemetry2_struct)
        return {"header": hdr, "cars": cars}

    def _decode_event_details(self, code: str, details: bytes) -> dict[str, Any]:
        if code == "COLL" and len(details) >= 3:
            return {
                "vehicle1_index": int(details[0]),
                "vehicle2_index": int(details[1]),
                "severity": int(details[2]),
            }
        if code == "PMEN" and len(details) >= 1:
            return {"reason": int(details[0])}
        if code in ("PMDI", "OVEN", "OVDI"):
            return {}
        return super()._decode_event_details(code, details)

    def _telemetry2_override(
        self,
        raw: RawSnapshot,
        frame: CanonicalFrame,
        changed_channels: set[str],
    ) -> None:
        if "f1.car_telemetry_2" not in raw.slots:
            return
        if not (changed_channels & {"f1.car_telemetry_2", "f1.car_status", "f1.car_telemetry"}):
            return
        parsed = self.parse_car_telemetry2_packet(raw.slots["f1.car_telemetry_2"].data)
        car = self._player_car(parsed)
        if car is None:
            return
        telemetry2 = {
            "active_aero_mode": int(car[0]),
            "active_aero_available": bool(car[1]),
            "active_aero_activation_distance": int(car[2]),
            "overtake_available": bool(car[3]),
            "overtake_active": bool(car[4]),
            "overtake_activation_distance": int(car[5]),
            "regulations_2026": bool(car[6]),
            "driving_wrong_way": bool(car[7]),
        }
        own = frame.own_car or OwnCarState()
        regs_2026 = telemetry2["regulations_2026"]
        own.regulations_2026 = regs_2026
        if regs_2026:
            own.overtake_available = telemetry2["overtake_available"]
            own.overtake_active = telemetry2["overtake_active"]
            own.drs_allowed = telemetry2["overtake_available"] or telemetry2["active_aero_available"]
            own.drs_active = telemetry2["overtake_active"] or (telemetry2["active_aero_mode"] == 1)
        else:
            own.overtake_available = None
            own.overtake_active = None
            own.ers_harvest_limit_per_lap_j = None
            if own.ers_deploy_mode == "boost":
                own.ers_deploy_mode = "overtake"
        frame.own_car = own

    def overrides(self) -> list[Callable[[RawSnapshot, CanonicalFrame, set[str]], None]]:
        return [*super().overrides(), self._telemetry2_override]

    def override_channels(self) -> dict[str, tuple[str, ...]]:
        channels = super().override_channels()
        channels["own_car"] = ("f1.car_telemetry_2",)
        return channels

    def native_override_fields(self) -> tuple[str, ...]:
        return (
            *super().native_override_fields(),
            "own_car.overtake_available",
            "own_car.overtake_active",
            "own_car.regulations_2026",
        )





F1_26_SPEC = F126Spec()
