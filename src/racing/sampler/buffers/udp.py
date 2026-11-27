"""UDP TelemetryBuffer with atomic slot swaps and non-overwriting discrete event queue."""

from __future__ import annotations

from collections import deque
import logging
import socket
import threading
import time
from typing import Callable

from racing.sampler.buffers.base import RawEvent, RawSlot, RawSnapshot, TelemetryBuffer

logger = logging.getLogger("racing.sampler.udp")

PacketClassifier = Callable[[bytes], tuple[str, bool]]


def _default_classifier(_payload: bytes) -> tuple[str, bool]:
    return ("udp", False)


class UdpBuffer(TelemetryBuffer):
    """Receives UDP datagrams on a listener thread and exposes lock-free-style snapshots."""

    def __init__(
        self,
        *,
        host: str = "0.0.0.0",
        port: int = 20777,
        classifier: PacketClassifier | None = None,
        bind_socket: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.host = host
        self.port = int(port)
        self._classifier = classifier or _default_classifier
        self._bind_socket = bind_socket
        self._clock = clock

        self._lock = threading.Lock()
        self._slots: dict[str, RawSlot] = {}
        self._events: deque[RawEvent] = deque()
        self._seq = 0
        self._last_ts = 0.0

        self._sock: socket.socket | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._is_open = False
        self._first_packet_logged = False

    @property
    def bound_port(self) -> int:
        """Return the local UDP port currently bound by this buffer."""
        if self._sock is not None:
            return int(self._sock.getsockname()[1])
        return self.port

    def open(self) -> None:
        if self._is_open:
            return
        self._stop_event.clear()
        self._first_packet_logged = False
        if self._bind_socket:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.host, self.port))
            sock.settimeout(0.1)
            self._sock = sock
            logger.info("UDP listener bound on %s:%d", self.host, self.bound_port)
            self._thread = threading.Thread(
                target=self._listen_loop,
                name=f"udp-buffer-{self.port}",
                daemon=True,
            )
            self._thread.start()
        self._is_open = True

    def ingest_datagram(self, payload: bytes, timestamp_s: float | None = None) -> None:
        """Classify and store a raw UDP datagram as either a slot swap or a queued event."""
        channel, is_event = self._classifier(payload)
        ts = self._clock() if timestamp_s is None else float(timestamp_s)
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._last_ts = ts
            if is_event:
                self._events.append(
                    RawEvent(channel=channel, data=payload, timestamp_s=ts, seq=seq)
                )
            else:
                self._slots[channel] = RawSlot(
                    channel=channel, data=payload, timestamp_s=ts, seq=seq
                )
        if not self._first_packet_logged:
            self._first_packet_logged = True
            logger.info(
                "First UDP datagram ingested (channel=%s, is_event=%s, bytes=%d)",
                channel,
                is_event,
                len(payload),
            )
        elif logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "UDP datagram seq=%d channel=%s is_event=%s bytes=%d",
                seq,
                channel,
                is_event,
                len(payload),
            )

    def snapshot(self) -> RawSnapshot:
        with self._lock:
            slots = dict(self._slots)
            events = tuple(self._pop_events_locked())
            ts = self._last_ts
        return RawSnapshot(timestamp_s=ts, slots=slots, events=events)

    def drain_events(self) -> list[RawEvent]:
        with self._lock:
            return self._pop_events_locked()

    def close(self) -> None:
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._is_open:
            logger.debug("UDP listener closed (packets=%d)", self._seq)
        self._is_open = False

    def _listen_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop_event.is_set():
            try:
                payload, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._first_packet_logged:
                logger.info("Receiving UDP packets from %s:%d (%d bytes)", addr[0], addr[1], len(payload))
            self.ingest_datagram(payload)

    def _pop_events_locked(self) -> list[RawEvent]:
        drained: list[RawEvent] = []
        while self._events:
            drained.append(self._events.popleft())
        return drained
