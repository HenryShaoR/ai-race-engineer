"""racing-record: classifying F1 packets while recording."""

from __future__ import annotations

import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path

from racing.devtools.record import record_udp
from racing.sampler.buffers.replay import RecordingReader, RecordType
from tests.support.f1_packets import F1_26_PACKETS, sample_f1_packets


class RecordTests(unittest.TestCase):
    def test_record_udp_auto_classifies_f1_26_packets_and_flbk_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "f1_26_capture.rec"
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe_sock.bind(("127.0.0.1", 0))
            port = probe_sock.getsockname()[1]
            probe_sock.close()

            pkts = sample_f1_packets(session_uid=9090, lap=2)
            flbk_pkt = F1_26_PACKETS.pack_event_packet("FLBK", struct.pack("<If", 1234, 56.75), session_uid=9090)

            def send_packets() -> None:
                time.sleep(0.05)
                sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sender.sendto(pkts["f1.session"], ("127.0.0.1", port))
                    sender.sendto(pkts["f1.lap_data"], ("127.0.0.1", port))
                    sender.sendto(flbk_pkt, ("127.0.0.1", port))
                finally:
                    sender.close()

            thread = threading.Thread(target=send_packets, daemon=True)
            thread.start()
            count = record_udp(
                port=port,
                output_path=rec_path,
                game_id="f1_26",
                host="127.0.0.1",
                duration_s=2.0,
                max_packets=3,
            )
            thread.join(timeout=2.0)

            self.assertEqual(count, 3)
            header, records = RecordingReader(rec_path).read_all()
            self.assertEqual(header.game_id, "f1_26")
            self.assertEqual([(r.record_type, r.channel) for r in records], [
                (RecordType.SLOT, "f1.session"),
                (RecordType.SLOT, "f1.lap_data"),
                (RecordType.EVENT, "f1.event"),
            ])
