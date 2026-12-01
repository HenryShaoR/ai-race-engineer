"""NativeEventRule: the decoder's native events as canonical events."""

from __future__ import annotations

from racing.common.canonical import CanonicalFrame, NativeCode, NativeEvent
from racing.common.events.catalog import EventType
from racing.common.events.penalties import PenaltyKind
from racing.sampler.context import FrameContext
from racing.sampler.rules.base import EmittedEvent, EventRule

# drs_state_changed: whether the aid is available after the event.
_AERO_ENABLED = {
    NativeCode.DRS_ENABLED: True,
    NativeCode.DRS_DISABLED: False,
    NativeCode.OVERTAKE_MODE_ENABLED: True,
    NativeCode.OVERTAKE_MODE_DISABLED: False,
    NativeCode.PARTIAL_STRAIGHT_MODE_STARTED: False,
    NativeCode.PARTIAL_STRAIGHT_MODE_ENDED: False,
}
_SERVED = {NativeCode.DRIVE_THROUGH_SERVED: PenaltyKind.DRIVE_THROUGH, NativeCode.STOP_GO_SERVED: PenaltyKind.STOP_GO}


def _catalog_event(
    event_type: EventType,
    native: NativeEvent,
    lap: int | None,
    dedupe_key: str,
    payload: dict,
    expire_types: tuple[EventType, ...] = (),
) -> EmittedEvent:
    return EmittedEvent.from_catalog(
        event_type, lap=lap, created_at=native.timestamp_s, dedupe_key=dedupe_key,
        payload=payload, expire_types=expire_types,
    )


def map_native_event(native: NativeEvent, lap: int | None) -> EmittedEvent | None:
    code = native.code
    payload = {"native_code": code.value, **native.payload}
    if code is NativeCode.CHEQUERED_FLAG:
        return _catalog_event(EventType.RACE_FINISHED, native, lap, f"native:{code.value}", payload)
    if code is NativeCode.RED_FLAG:
        return _catalog_event(
            EventType.RED_FLAG, native, lap, f"native:{code.value}:{lap}", payload, expire_types=(EventType.YELLOW_FLAG,)
        )
    if code is NativeCode.PENALTY_ISSUED:
        key = f"native:{code.value}:{native.timestamp_s:.3f}:{native.payload.get('penalty_type')}"
        return _catalog_event(EventType.PENALTY_ISSUED, native, native.payload.get("lap", lap), key, payload)
    if code in _SERVED:
        if native.payload.get("is_player") is False:
            return None
        payload = {"native_code": code.value, "penalty": _SERVED[code], **native.payload}
        return _catalog_event(EventType.PENALTY_SERVED, native, lap, f"native:{code.value}:{native.timestamp_s:.3f}", payload)
    if code in _AERO_ENABLED:
        payload = {"enabled": _AERO_ENABLED[code], **payload}
        return _catalog_event(EventType.DRS_STATE_CHANGED, native, lap, f"native:{code.value}:{lap}", payload)
    return None


class NativeEventRule(EventRule):
    """Chequered flag, red flag, penalties and aero-aid changes the game reports directly."""

    def evaluate(self, frame: CanonicalFrame, ctx: FrameContext) -> list[EmittedEvent]:
        lap = frame.own_car.current_lap if frame.own_car is not None else None
        return [ev for native in frame.native_events if (ev := map_native_event(native, lap)) is not None]
