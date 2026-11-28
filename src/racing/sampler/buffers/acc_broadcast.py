"""ACC broadcasting API client exposed as a TelemetryBuffer.

Unlike F1's UDP feed, ACC's broadcasting API is request/response: the client registers with the
game, which then streams realtime updates back to the client's source address. One socket sends
and receives.

Channels (disjoint from the shared-memory channel names, so this buffer can sit in a
CompositeBuffer next to ShmBuffer and in one recording):

- ``udp.registration``  latest REGISTRATION_RESULT
- ``udp.realtime``      latest REALTIME_UPDATE (session-wide)
- ``udp.car.<idx>``     latest REALTIME_CAR_UPDATE per car
- ``udp.entry_list``    latest ENTRY_LIST
- ``udp.entry.<idx>``   latest ENTRY_LIST_CAR per car
- ``udp.track``         latest TRACK_DATA
- ``udp.event``         BROADCASTING_EVENT messages, queued as events
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Protocol

from racing.sampler.buffers.base import RawEvent, RawSlot, RawSnapshot, TelemetryBuffer
from racing.sampler.protocols.acc_broadcast import (
    DEFAULT_BROADCASTING_PORT,
    DEFAULT_CONNECTION_PASSWORD,
    BroadcastParseError,
    Inbound,
    RegistrationResult,
    encode_register,
    encode_request_entry_list,
    encode_request_track_data,
    encode_unregister,
    parse_message,
)
from racing.sampler.protocols.acc_broadcasting_settings import default_broadcasting_json, read_broadcasting_json

logger = logging.getLogger("racing.sampler.acc_broadcast")

CHANNEL_PREFIX = "udp."
REGISTRATION_CHANNEL = "udp.registration"
REALTIME_CHANNEL = "udp.realtime"
CAR_CHANNEL_PREFIX = "udp.car."
ENTRY_LIST_CHANNEL = "udp.entry_list"
ENTRY_CHANNEL_PREFIX = "udp.entry."
TRACK_CHANNEL = "udp.track"
EVENT_CHANNEL = "udp.event"

# Windows: stop a send to a closed port from failing the next recvfrom with WSAECONNRESET.
_SIO_UDP_CONNRESET = getattr(socket, "SIO_UDP_CONNRESET", 0x9800000C)

DatagramHook = Callable[[str, bool, bytes, float], None]


class _Socket(Protocol):
    def sendto(self, data: bytes, address: tuple[str, int]) -> int: ...
    def recvfrom(self, bufsize: int) -> tuple[bytes, tuple[str, int]]: ...
    def settimeout(self, value: float | None) -> None: ...
    def close(self) -> None: ...


def classify_broadcast(data: bytes) -> tuple[str, bool] | None:
    """Map an inbound datagram to (channel, is_event), or None if it is not a known message."""
    if not data:
        return None
    kind = data[0]
    if kind == Inbound.REALTIME_CAR_UPDATE and len(data) >= 3:
        return (f"{CAR_CHANNEL_PREFIX}{struct.unpack_from('<H', data, 1)[0]}", False)
    if kind == Inbound.ENTRY_LIST_CAR and len(data) >= 3:
        return (f"{ENTRY_CHANNEL_PREFIX}{struct.unpack_from('<H', data, 1)[0]}", False)
    fixed = {
        Inbound.REGISTRATION_RESULT: (REGISTRATION_CHANNEL, False),
        Inbound.REALTIME_UPDATE: (REALTIME_CHANNEL, False),
        Inbound.ENTRY_LIST: (ENTRY_LIST_CHANNEL, False),
        Inbound.TRACK_DATA: (TRACK_CHANNEL, False),
        Inbound.BROADCASTING_EVENT: (EVENT_CHANNEL, True),
    }
    return fixed.get(kind)


def _default_socket_factory() -> _Socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ioctl = getattr(sock, "ioctl", None)
    if ioctl is not None:
        try:
            ioctl(_SIO_UDP_CONNRESET, False)
        except (OSError, ValueError):
            pass
    sock.bind(("0.0.0.0", 0))
    return sock


def resolve_client_settings(
    *,
    port: int | None,
    password: str | None,
    command_password: str | None,
    settings_path: Path | None = None,
) -> tuple[int, str, str, list[str]]:
    """Fill ``None`` (auto) values from broadcasting.json. Returns (port, pw, cmd_pw, warnings)."""
    warnings: list[str] = []
    needs_file = port is None or password is None or command_password is None
    settings = read_broadcasting_json(settings_path) if needs_file else None
    if needs_file and settings is None:
        where = settings_path or default_broadcasting_json()
        warnings.append(
            f"ACC broadcasting.json not found or unreadable at {where}; using port "
            f"{DEFAULT_BROADCASTING_PORT} and password {DEFAULT_CONNECTION_PASSWORD!r}. "
            "Set updListenerPort (for example 9000) in that file to enable leaderboard, gaps and lap validity."
        )
    if port is None:
        if settings is not None and settings.port > 0:
            port = settings.port
        else:
            if settings is not None:
                warnings.append(
                    f"ACC broadcasting is disabled (updListenerPort is 0 in {settings.path}). "
                    "Set it to 9000 and restart ACC to enable leaderboard, gaps and lap validity."
                )
            port = DEFAULT_BROADCASTING_PORT
    if password is None:
        password = settings.connection_password if settings is not None else DEFAULT_CONNECTION_PASSWORD
    if command_password is None:
        command_password = settings.command_password if settings is not None else ""
    return port, password, command_password, warnings


class AccBroadcastBuffer(TelemetryBuffer):
    """Registers with ACC's broadcasting API and keeps the latest message per channel."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 9000,
        connection_password: str = "asd",
        command_password: str = "",
        update_interval_ms: int = 250,
        display_name: str = "AiRaceEngineer",
        register_interval_s: float = 2.0,
        silence_timeout_s: float = 3.0,
        entry_list_throttle_s: float = 1.0,
        socket_factory: Callable[[], _Socket] | None = None,
        start_thread: bool = True,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        on_datagram: DatagramHook | None = None,
    ) -> None:
        self.address = (host, int(port))
        self._connection_password = connection_password
        self._command_password = command_password
        self._update_interval_ms = int(update_interval_ms)
        self._display_name = display_name
        self._register_interval_s = register_interval_s
        self._silence_timeout_s = silence_timeout_s
        self._entry_list_throttle_s = entry_list_throttle_s
        self._socket_factory = socket_factory or _default_socket_factory
        self._start_thread = start_thread
        self._clock = clock
        self._monotonic = monotonic
        self.on_datagram = on_datagram

        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._slots: dict[str, RawSlot] = {}
        self._events: deque[RawEvent] = deque()
        self._seq = 0
        self._last_ts = 0.0

        self._sock: _Socket | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._is_open = False

        self.connection_id: int | None = None
        self.registration: RegistrationResult | None = None
        self._last_register_sent: float | None = None
        self._last_rx: float | None = None
        self._last_entry_request: float | None = None
        self._known_cars: set[int] = set()
        self._session_index: int | None = None
        self._error_logged = False
        self._waiting_logged = False

    # ---------------------------------------------------------------- lifecycle

    @property
    def registered(self) -> bool:
        return self.connection_id is not None

    def open(self) -> None:
        if self._is_open:
            return
        self._stop_event.clear()
        sock = self._socket_factory()
        sock.settimeout(0.1)
        self._sock = sock
        self._is_open = True
        logger.info(
            "ACC broadcasting client sending to %s:%d (update every %d ms)",
            self.address[0],
            self.address[1],
            self._update_interval_ms,
        )
        self.pump()
        if self._start_thread:
            self._thread = threading.Thread(target=self._loop, name="acc-broadcast", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._sock is not None:
            if self.connection_id is not None:
                self._send(encode_unregister(self.connection_id))
            try:
                self._sock.close()
            finally:
                self._sock = None
        self.connection_id = None
        self._is_open = False

    # ---------------------------------------------------------------- buffer API

    def snapshot(self) -> RawSnapshot:
        with self._lock:
            slots = dict(self._slots)
            events = tuple(self._pop_events_locked())
            ts = self._last_ts
        return RawSnapshot(timestamp_s=ts, slots=slots, events=events)

    def drain_events(self) -> list[RawEvent]:
        with self._lock:
            return self._pop_events_locked()

    # ---------------------------------------------------------------- protocol

    def pump(self) -> None:
        """Run the periodic protocol work: (re-)register and detect a silent game."""
        now = self._monotonic()
        if self.connection_id is not None and self._last_rx is not None:
            if now - self._last_rx > self._silence_timeout_s:
                logger.warning(
                    "ACC broadcasting silent for %.1fs; re-registering (game closed or restarted?)",
                    now - self._last_rx,
                )
                self._send(encode_unregister(self.connection_id))
                self.connection_id = None
                self._last_register_sent = None
        if self.connection_id is None:
            if (
                self._last_register_sent is None
                or now - self._last_register_sent >= self._register_interval_s
            ):
                self._last_register_sent = now
                self._send(
                    encode_register(
                        self._display_name,
                        self._connection_password,
                        self._update_interval_ms,
                        self._command_password,
                    )
                )

    def handle_datagram(self, data: bytes, timestamp_s: float | None = None) -> None:
        """Process one inbound datagram: protocol bookkeeping, then store it on its channel."""
        route = classify_broadcast(data)
        if route is None:
            logger.debug("Ignoring unknown broadcasting datagram (%d bytes)", len(data))
            return
        try:
            msg = parse_message(data)
        except BroadcastParseError as exc:
            logger.debug("Dropping malformed broadcasting datagram: %s", exc)
            return
        self._last_rx = self._monotonic()
        self._react(data[0], msg)

        channel, is_event = route
        ts = self._clock() if timestamp_s is None else float(timestamp_s)
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._last_ts = ts
            if is_event:
                self._events.append(RawEvent(channel=channel, data=data, timestamp_s=ts, seq=seq))
            else:
                self._slots[channel] = RawSlot(channel=channel, data=data, timestamp_s=ts, seq=seq)
        hook = self.on_datagram
        if hook is not None:
            hook(channel, is_event, data, ts)

    def _react(self, kind: int, msg: object) -> None:
        if kind == Inbound.REGISTRATION_RESULT:
            assert isinstance(msg, RegistrationResult)
            self.registration = msg
            if msg.success:
                self.connection_id = msg.connection_id
                self._error_logged = False
                logger.info(
                    "Registered with ACC broadcasting (connection %d%s)",
                    msg.connection_id,
                    ", read-only" if msg.readonly else "",
                )
                self._request_entry_list(force=True)
                self._send(encode_request_track_data(msg.connection_id))
            elif not self._error_logged:
                self._error_logged = True
                logger.error(
                    "ACC refused broadcasting registration: %s (check connectionPassword in broadcasting.json)",
                    msg.error or "no reason given",
                )
            return
        if self.connection_id is None:
            return
        if kind == Inbound.ENTRY_LIST:
            self._known_cars = set(msg.car_indices)  # type: ignore[attr-defined]
        elif kind == Inbound.REALTIME_CAR_UPDATE:
            if msg.car_index not in self._known_cars:  # type: ignore[attr-defined]
                self._request_entry_list()
        elif kind == Inbound.REALTIME_UPDATE:
            session_index = msg.session_index  # type: ignore[attr-defined]
            if self._session_index is not None and session_index != self._session_index:
                logger.info("ACC session changed (index %s -> %s)", self._session_index, session_index)
                self._request_entry_list(force=True)
                self._send(encode_request_track_data(self.connection_id))
            self._session_index = session_index

    def _request_entry_list(self, *, force: bool = False) -> None:
        if self.connection_id is None:
            return
        now = self._monotonic()
        if (
            not force
            and self._last_entry_request is not None
            and now - self._last_entry_request < self._entry_list_throttle_s
        ):
            return
        self._last_entry_request = now
        self._send(encode_request_entry_list(self.connection_id))

    def _send(self, payload: bytes) -> None:
        sock = self._sock
        if sock is None:
            return
        with self._send_lock:
            try:
                sock.sendto(payload, self.address)
            except OSError as exc:
                logger.debug("Broadcasting send failed: %s", exc)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                data, _addr = sock.recvfrom(65535)
            except socket.timeout:
                data = None
            except ConnectionResetError:
                data = None  # nothing listening on the game port yet
            except OSError:
                if self._stop_event.is_set():
                    return
                data = None
            if data:
                self.handle_datagram(data)
                self._waiting_logged = False
            elif self.connection_id is None and not self._waiting_logged:
                self._waiting_logged = True
                logger.info("Waiting for ACC broadcasting to answer (is the game running?)")
            self.pump()

    def _pop_events_locked(self) -> list[RawEvent]:
        drained = list(self._events)
        self._events.clear()
        return drained
