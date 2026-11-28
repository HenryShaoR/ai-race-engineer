"""EA Sports F1 26 Season Pack UDP specification extending F1 25."""

from __future__ import annotations

import struct
from typing import Any, Callable

from racing.common.canonical import CanonicalFrame, NativeCode, OwnCarState
from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.decoders.maps.f1_25 import F1Packets, F125Spec
from racing.sampler.decoders.overrides import FrameOverride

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

    def parsers(self) -> dict[str, Callable[[bytes], Any]]:
        return {**super().parsers(), "f1.car_telemetry_2": self.parse_car_telemetry2_packet}

    def overrides(self) -> list[FrameOverride[F1Packets]]:
        return [*super().overrides(), Telemetry2Override()]


class Telemetry2Override(FrameOverride[F1Packets]):
    """2026 regulations: Overtake Mode and active aero from the car telemetry 2 packet.

    Under the 2025 rules (regulations_2026 false) the 2026-only fields are cleared and the
    ``boost`` deploy mode is the old ``overtake``.
    """

    channels = frozenset({"f1.car_telemetry_2", "f1.car_status", "f1.car_telemetry"})
    provides = (
        "own_car.overtake_available", "own_car.overtake_active", "own_car.regulations_2026", "session.ruleset"
    )
    freshness = {"own_car": ("f1.car_telemetry_2",)}

    def apply(self, view: F1Packets, raw: RawSnapshot, frame: CanonicalFrame) -> None:
        car = view.player(raw, "f1.car_telemetry_2")
        if car is None:
            return
        aero_mode, aero_available, _aero_distance = int(car[0]), bool(car[1]), int(car[2])
        overtake_available, overtake_active, regs_2026 = bool(car[3]), bool(car[4]), bool(car[6])
        if frame.session is not None:
            frame.session.ruleset = "f1_26" if regs_2026 else "f1_25"
        own = frame.own_car or OwnCarState()
        own.regulations_2026 = regs_2026
        if regs_2026:
            own.overtake_available = overtake_available
            own.overtake_active = overtake_active
            own.drs_allowed = overtake_available or aero_available
            own.drs_active = overtake_active or aero_mode == 1
        else:
            own.overtake_available = None
            own.overtake_active = None
            own.ers_harvest_limit_per_lap_j = None
            if own.ers_deploy_mode == "boost":
                own.ers_deploy_mode = "overtake"
        frame.own_car = own


F1_26_SPEC = F126Spec()
