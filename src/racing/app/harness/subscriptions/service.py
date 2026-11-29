"""SubscriptionService managing per-session event preferences, presets, and mutes."""

from __future__ import annotations

from typing import Any, Callable

from racing.app.harness.records import EventRecord
from racing.app.harness.repositories.base import (
    RaceRepository,
    SessionRecord,
    SubscriptionRecord,
    SubscriptionRepository,
)
from racing.app.harness.services.health import enrich_capabilities
from racing.common.canonical import DomainName, FlagsState, FlagType, Provenance, SafetyCarStatus, SessionType
from racing.common.events.catalog import (
    EVENT_CATALOG,
    EventType,
    get_preset_for_session,
    is_mandatory,
)
from racing.common.games import tyre_warning_pct
from racing.common.race_math import lap_fraction, race_laps_remaining

_SIMPLE_FLAG_EVENTS: dict[str, FlagType] = {
    "blue_flag": FlagType.BLUE,
    "last_lap": FlagType.WHITE,
    "black_flag": FlagType.BLACK,
    "orange_flag": FlagType.ORANGE,
}

class SubscriptionService:
    """Manages event subscriptions, session-type defaults, lap-based mutes, and filtering."""

    def __init__(
        self,
        race_repo: RaceRepository,
        sub_repo: SubscriptionRepository,
    ) -> None:
        self._race_repo = race_repo
        self._sub_repo = sub_repo

    def current_lap(self, session_id: int) -> int | None:
        """Return the player's latest known lap number for the session, if any."""
        own_snap = self._race_repo.current(DomainName.OWN_CAR, session_id=session_id)
        if own_snap is None or own_snap.state is None:
            return None
        return own_snap.state.current_lap

    def effective_capabilities(self, session: SessionRecord | None) -> dict[str, Provenance]:
        """Return effective capabilities (native + derived) for the given session."""
        if session is None:
            return {}
        return enrich_capabilities(session.capabilities)

    def _is_supported(self, event_type: str, effective_caps: dict[str, Provenance]) -> bool:
        spec = EVENT_CATALOG.get(event_type)
        if spec is None:
            return False
        if not effective_caps:
            return True
        return all(
            effective_caps.get(field_path, Provenance.UNAVAILABLE) != Provenance.UNAVAILABLE
            for field_path in spec.required_capabilities
        )

    def _ensure_session_subscriptions(
        self,
        session: SessionRecord,
    ) -> dict[str, SubscriptionRecord]:
        existing = self._sub_repo.list_for_session(session.id)
        preset = get_preset_for_session(session.session_type)

        if not existing:
            seed_rows = [
                SubscriptionRecord(
                    session_id=session.id,
                    event_type=ev_type,
                    subscribed=True if is_mandatory(ev_type) else bool(preset.get(ev_type, False)),
                    params={"source": "preset", "session_type": session.session_type.value},
                    muted_until_lap=None,
                )
                for ev_type in EVENT_CATALOG
            ]
            self._sub_repo.upsert_many(session.id, seed_rows, overwrite=False)
            return self._sub_repo.list_for_session(session.id)

        missing_rows: list[SubscriptionRecord] = []
        upgrade_rows: list[SubscriptionRecord] = []
        for ev_type in EVENT_CATALOG:
            row = existing.get(ev_type)
            default_sub = True if is_mandatory(ev_type) else bool(preset.get(ev_type, False))
            if row is None:
                missing_rows.append(
                    SubscriptionRecord(
                        session_id=session.id,
                        event_type=ev_type,
                        subscribed=default_sub,
                        params={"source": "preset", "session_type": session.session_type.value},
                        muted_until_lap=None,
                    )
                )
                continue

            if is_mandatory(ev_type) and (not row.subscribed or row.muted_until_lap is not None):
                upgrade_rows.append(
                    SubscriptionRecord(
                        session_id=session.id,
                        event_type=ev_type,
                        subscribed=True,
                        params=dict(row.params),
                        muted_until_lap=None,
                    )
                )
                continue

            if (
                session.session_type != SessionType.UNKNOWN
                and row.params.get("source") == "preset"
                and row.params.get("session_type") == SessionType.UNKNOWN.value
            ):
                upgrade_rows.append(
                    SubscriptionRecord(
                        session_id=session.id,
                        event_type=ev_type,
                        subscribed=default_sub,
                        params={"source": "preset", "session_type": session.session_type.value},
                        muted_until_lap=None,
                    )
                )

        if missing_rows:
            self._sub_repo.upsert_many(session.id, missing_rows, overwrite=False)
        if upgrade_rows:
            self._sub_repo.upsert_many(session.id, upgrade_rows, overwrite=True)

        if missing_rows or upgrade_rows:
            return self._sub_repo.list_for_session(session.id)
        return existing

    def _clear_expired_mutes(
        self,
        session: SessionRecord,
        rows: dict[str, SubscriptionRecord],
        curr_lap: int | None,
    ) -> dict[str, SubscriptionRecord]:
        if curr_lap is None:
            return rows
        updated = False
        for ev_type, row in list(rows.items()):
            if row.muted_until_lap is not None and curr_lap >= row.muted_until_lap:
                self._sub_repo.upsert(
                    session.id,
                    ev_type,
                    subscribed=row.subscribed,
                    muted_until_lap=None,
                    params=row.params,
                )
                rows[ev_type] = SubscriptionRecord(
                    session_id=row.session_id,
                    event_type=row.event_type,
                    subscribed=row.subscribed,
                    params=row.params,
                    muted_until_lap=None,
                )
                updated = True
        return rows if not updated else rows

    def _detect_active_state(
        self,
        event_type: str,
        session: SessionRecord,
    ) -> tuple[bool, str | None]:
        """Whether the condition the event type announces is already true (and why)."""
        detector = self._active_detectors().get(event_type)
        if detector is None:
            return False, None
        flags_snap = self._race_repo.current(DomainName.FLAGS, session_id=session.id)
        return detector(event_type, session, flags_snap.state if flags_snap is not None else None)

    def _active_detectors(self) -> dict[str, Callable[[str, SessionRecord, FlagsState | None], tuple[bool, str | None]]]:
        return {
            EventType.YELLOW_FLAG: self._active_yellow,
            EventType.RED_FLAG: self._active_red,
            EventType.GREEN_FLAG: self._active_green,
            **{t: self._active_simple_flag for t in _SIMPLE_FLAG_EVENTS},
            EventType.RACE_FINISHED: self._active_race_finished,
            EventType.SAFETY_CAR: self._active_safety_car,
            EventType.LOW_FUEL: self._active_low_fuel,
            EventType.TYRE_WEAR_WARNING: self._active_tyre_wear,
            EventType.CAR_DAMAGE: self._active_car_damage,
            EventType.DRS_STATE_CHANGED: self._active_drs,
            EventType.PIT_ENTRY: self._active_in_pits,
            EventType.PIT_EXIT: self._active_in_pits,
            EventType.TELEMETRY_LOST: self._active_telemetry_lost,
        }

    def _active_yellow(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        if flags is None:
            return False, None
        if flags.flag in (FlagType.YELLOW, FlagType.DOUBLE_YELLOW) or any(
            sf in (FlagType.YELLOW, FlagType.DOUBLE_YELLOW) for sf in flags.sector_flags
        ):
            return True, f"Yellow flag currently active ({flags.flag.value})"
        return False, None

    def _active_red(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        if flags is None:
            return False, None
        if flags.flag == FlagType.RED:
            return True, "Red flag is currently active"
        return False, None

    def _active_green(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        if flags is None:
            return False, None
        if flags.flag == FlagType.GREEN:
            return True, "Green flag is currently active"
        return False, None

    def _active_simple_flag(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        if flags is None:
            return False, None
        if flags.flag == _SIMPLE_FLAG_EVENTS[event_type]:
            return True, f"{flags.flag.value.capitalize()} flag is currently shown"
        return False, None

    def _active_race_finished(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        if (flags is not None and flags.flag == FlagType.CHEQUERED) or session.ended_at is not None:
            return True, "Chequered flag / session finished is already active"
        return False, None

    def _active_safety_car(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        if flags is None:
            return False, None
        if flags.safety_car in (SafetyCarStatus.VIRTUAL, SafetyCarStatus.FULL):
            return True, f"Safety car currently active ({flags.safety_car.value})"
        return False, None

    def _active_low_fuel(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        fuel_snap = self._race_repo.current(DomainName.FUEL, session_id=session.id)
        fuel = fuel_snap.state if fuel_snap is not None else None
        if fuel is not None:
            rem = fuel.fuel_remaining_laps
            margin = fuel.fuel_margin_laps
            if margin is None and rem is not None:
                sess_snap = self._race_repo.current(DomainName.SESSION, session_id=session.id)
                own_snap = self._race_repo.current(DomainName.OWN_CAR, session_id=session.id)
                sess_state = sess_snap.state if sess_snap is not None else None
                own_car = own_snap.state if own_snap is not None else None
                if (
                    sess_state is not None
                    and sess_state.session_type == SessionType.RACE
                    and sess_state.total_laps is not None
                    and sess_state.total_laps > 0
                    and own_car is not None
                    and own_car.current_lap is not None
                ):
                    fraction = lap_fraction(own_car.lap_distance_m, sess_state.track_length_m)
                    margin = rem - race_laps_remaining(sess_state.total_laps, own_car.current_lap, fraction)

            if margin is not None:
                if margin >= 0.0:
                    return False, None
                if rem is not None and rem <= 5.0:
                    return True, (
                        f"Low fuel condition already active "
                        f"({rem:.2f} laps remaining, {margin:+.2f} margin)"
                    )
                if margin <= -0.1:
                    return True, (
                        f"Low fuel condition already active ({margin:+.2f} laps margin)"
                    )
            elif rem is not None and rem <= 5.0:
                return True, (
                    f"Low fuel condition already active "
                    f"({rem:.2f} laps remaining)"
                )
        return False, None

    def _active_tyre_wear(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        tyres_snap = self._race_repo.current(DomainName.TYRES, session_id=session.id)
        worn = tyres_snap.state.most_worn() if tyres_snap is not None and tyres_snap.state is not None else None
        if worn is not None and worn[1] >= tyre_warning_pct(session.game_id):
            return True, f"High tyre wear already active (max {worn[1]:.1f}%)"
        return False, None

    def _active_car_damage(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        own_snap = self._race_repo.current(DomainName.OWN_CAR, session_id=session.id)
        own = own_snap.state if own_snap is not None else None
        if own is None:
            return False, None
        present = [
            f"{label} {pct:.0f}%"
            for label, pct in (
                ("aero", own.aero_damage_pct),
                ("engine", own.engine_damage_pct),
                ("suspension", own.suspension_damage_pct),
            )
            if pct
        ]
        present += [label for label, flag in (("engine failed", own.engine_failed),
                                               ("part detached", own.part_detached),
                                               ("engine overheating", own.engine_overheating)) if flag]
        if present:
            return True, f"Car damage already present ({', '.join(present)})"
        return False, None

    def _active_drs(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        own_snap = self._race_repo.current(DomainName.OWN_CAR, session_id=session.id)
        if own_snap is not None and own_snap.state is not None and own_snap.state.drs_allowed is True:
            return True, "DRS is currently enabled"
        return False, None

    def _active_in_pits(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        own_snap = self._race_repo.current(DomainName.OWN_CAR, session_id=session.id)
        if own_snap is not None and own_snap.state is not None and own_snap.state.in_pits is True:
            return True, "Car is currently in the pit lane"
        return False, None

    def _active_telemetry_lost(self, event_type: str, session: SessionRecord, flags: FlagsState | None) -> tuple[bool, str | None]:
        hb = self._race_repo.heartbeat()
        if hb is None or hb.status != "running":
            status = hb.status if hb is not None else "missing"
            return True, f"Sampler heartbeat is not running (status={status})"
        return False, None

    def catalog(self) -> list[dict[str, Any]]:
        """Return every event type with subscription status, mute state, and game support."""
        session = self._race_repo.active_session()
        effective_caps = self.effective_capabilities(session)
        if session is not None:
            rows = self._ensure_session_subscriptions(session)
            curr_lap = self.current_lap(session.id)
            rows = self._clear_expired_mutes(session, rows, curr_lap)
        else:
            preset = get_preset_for_session(SessionType.RACE)
            curr_lap = None
            rows = {
                ev_type: SubscriptionRecord(
                    session_id=0,
                    event_type=ev_type,
                    subscribed=True if is_mandatory(ev_type) else bool(preset.get(ev_type, False)),
                )
                for ev_type in EVENT_CATALOG
            }

        items: list[dict[str, Any]] = []
        for ev_type, spec in EVENT_CATALOG.items():
            row = rows.get(ev_type)
            subscribed = True if is_mandatory(ev_type) else bool(row.subscribed if row else False)
            muted_until = None if is_mandatory(ev_type) else (row.muted_until_lap if row else None)
            currently_muted = muted_until is not None and (
                curr_lap is None or curr_lap < muted_until
            )
            items.append(
                {
                    "event_type": ev_type,
                    "description": spec.description,
                    "priority": spec.priority,
                    "critical": spec.critical,
                    "mutable": spec.mutable,
                    "mandatory": not spec.mutable,
                    "subscribed": subscribed,
                    "muted_until_lap": muted_until,
                    "currently_muted": currently_muted,
                    "supported": self._is_supported(ev_type, effective_caps),
                }
            )
        return items

    def subscribe(self, event_type: str) -> dict[str, Any]:
        """Enable future notifications for an event type and report any active condition."""
        if event_type not in EVENT_CATALOG:
            raise ValueError(f"Unknown event type: '{event_type}'")
        session = self._race_repo.active_session()
        if session is None:
            raise RuntimeError("No active telemetry session")

        self._ensure_session_subscriptions(session)
        self._sub_repo.upsert(
            session.id,
            event_type,
            subscribed=True,
            muted_until_lap=None,
            params={"source": "user"},
        )
        effective_caps = self.effective_capabilities(session)
        supported = self._is_supported(event_type, effective_caps)
        active, active_state = self._detect_active_state(event_type, session)
        return {
            "event_type": event_type,
            "subscribed": True,
            "muted_until_lap": None,
            "applies_to": "future_events_only",
            "supported": supported,
            "currently_active": active,
            "active_state": active_state,
        }

    def unsubscribe(self, event_type: str) -> dict[str, Any]:
        """Disable future notifications for a non-mandatory event type."""
        if event_type not in EVENT_CATALOG:
            raise ValueError(f"Unknown event type: '{event_type}'")
        if is_mandatory(event_type):
            raise ValueError(f"Event '{event_type}' is mandatory and cannot be unsubscribed.")
        session = self._race_repo.active_session()
        if session is None:
            raise RuntimeError("No active telemetry session")

        self._ensure_session_subscriptions(session)
        self._sub_repo.upsert(
            session.id,
            event_type,
            subscribed=False,
            muted_until_lap=None,
            params={"source": "user"},
        )
        return {
            "event_type": event_type,
            "subscribed": False,
            "muted_until_lap": None,
        }

    def mute_for(self, event_type: str, laps: int) -> dict[str, Any]:
        """Temporarily silence a non-mandatory event type for a number of laps."""
        if event_type not in EVENT_CATALOG:
            raise ValueError(f"Unknown event type: '{event_type}'")
        if isinstance(laps, bool) or not isinstance(laps, int) or laps <= 0:
            raise ValueError("laps must be a positive integer")
        if is_mandatory(event_type):
            raise ValueError(f"Event '{event_type}' is mandatory and cannot be muted.")
        session = self._race_repo.active_session()
        if session is None:
            raise RuntimeError("No active telemetry session")

        rows = self._ensure_session_subscriptions(session)
        existing = rows.get(event_type)
        subscribed = existing.subscribed if existing is not None else True
        base_lap = self.current_lap(session.id) or 0
        muted_until = base_lap + laps
        self._sub_repo.upsert(
            session.id,
            event_type,
            subscribed=subscribed,
            muted_until_lap=muted_until,
            params={"source": "user"},
        )
        return {
            "event_type": event_type,
            "subscribed": subscribed,
            "from_lap": base_lap,
            "muted_for_laps": laps,
            "muted_until_lap": muted_until,
        }

    def is_wanted(self, event: EventRecord) -> bool:
        """Return True if an event passes mandatory, capability, subscription, and mute checks."""
        if is_mandatory(event.type):
            return True

        session = self._race_repo.get_session(event.session_id)
        if session is None:
            session = self._race_repo.active_session()

        if session is not None:
            effective_caps = self.effective_capabilities(session)
            if event.type in EVENT_CATALOG and not self._is_supported(event.type, effective_caps):
                return False
            rows = self._ensure_session_subscriptions(session)
            row = rows.get(event.type)
            if row is None:
                return False
            if not row.subscribed:
                return False
            if row.muted_until_lap is not None:
                eff_lap = (
                    event.lap
                    if event.lap is not None
                    else self.current_lap(session.id)
                )
                if eff_lap is None or eff_lap < row.muted_until_lap:
                    return False
                self._sub_repo.upsert(
                    session.id,
                    event.type,
                    subscribed=row.subscribed,
                    muted_until_lap=None,
                    params=row.params,
                )
            return True

        preset = get_preset_for_session(SessionType.RACE)
        return bool(preset.get(event.type, False))

    def active_summary(self) -> dict[str, Any]:
        """Return a compact summary of active and muted subscriptions for context/compaction."""
        items = self.catalog()
        subscribed = sorted(item["event_type"] for item in items if item["subscribed"])
        muted = {
            item["event_type"]: item["muted_until_lap"]
            for item in items
            if item["currently_muted"]
        }
        return {
            "subscribed": subscribed,
            "muted": muted,
        }
