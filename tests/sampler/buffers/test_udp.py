"""UdpBuffer: slots, the event queue, a live loopback socket and its clock."""

from __future__ import annotations

import socket
import unittest

from racing.sampler.buffers.base import RawSnapshot
from racing.sampler.buffers.udp import UdpBuffer
from racing.sampler.games.f1.auto import classify_f1_packet
from tests.support.f1_packets import F1_25_PACKETS, sample_f1_packets


class UdpBufferTests(unittest.TestCase):
    def test_udp_buffer_slot_swap_and_event_queue(self) -> None:
        buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
        buf.open()
        try:
            pkts = sample_f1_packets(speed_kph=250)
            buf.ingest_datagram(pkts["f1.car_telemetry"], timestamp_s=1.0)
            pkts2 = sample_f1_packets(speed_kph=310)
            buf.ingest_datagram(pkts2["f1.car_telemetry"], timestamp_s=1.1)
            buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("DRSE"), timestamp_s=1.2)
            buf.ingest_datagram(F1_25_PACKETS.pack_event_packet("CHQF"), timestamp_s=1.3)

            snap = buf.snapshot()
            self.assertEqual(len(snap.slots), 1)
            self.assertEqual(snap.slots["f1.car_telemetry"].data, pkts2["f1.car_telemetry"])
            self.assertEqual(len(snap.events), 2)
            self.assertEqual(buf.drain_events(), [])
        finally:
            buf.close()

    def test_udp_buffer_live_loopback(self) -> None:
        buf = UdpBuffer(host="127.0.0.1", port=0, classifier=classify_f1_packet, bind_socket=True)
        buf.open()
        try:
            pkts = sample_f1_packets(speed_kph=288)
            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sender.sendto(pkts["f1.session"], ("127.0.0.1", buf.bound_port))
                sender.sendto(F1_25_PACKETS.pack_event_packet("CHQF"), ("127.0.0.1", buf.bound_port))
            finally:
                sender.close()

            deadline = 0
            snap = buf.snapshot()
            while ("f1.session" not in snap.slots or not snap.events) and deadline < 20:
                import time

                time.sleep(0.02)
                deadline += 1
                next_snap = buf.snapshot()
                if next_snap.events:
                    snap = RawSnapshot(
                        timestamp_s=next_snap.timestamp_s,
                        slots=next_snap.slots,
                        events=snap.events + next_snap.events,
                    )
                else:
                    snap = RawSnapshot(
                        timestamp_s=next_snap.timestamp_s,
                        slots=next_snap.slots,
                        events=snap.events,
                    )
            self.assertIn("f1.session", snap.slots)
            self.assertEqual(len(snap.events), 1)
        finally:
            buf.close()

    def test_udp_buffer_default_clock_is_wall_clock(self) -> None:
        buf = UdpBuffer(classifier=classify_f1_packet, bind_socket=False)
        buf.open()
        try:
            pkts = sample_f1_packets(session_uid=4242)
            buf.ingest_datagram(pkts["f1.session"])
            snap = buf.snapshot()
            self.assertGreater(snap.timestamp_s, 1_000_000_000.0)
            self.assertGreater(snap.slots["f1.session"].timestamp_s, 1_000_000_000.0)
        finally:
            buf.close()
