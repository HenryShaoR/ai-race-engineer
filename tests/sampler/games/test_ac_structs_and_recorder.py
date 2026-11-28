"""Phase 4 tests: shared-memory recorder, AC/ACC struct layouts (self-contained, no fixtures)."""

from __future__ import annotations

import ctypes
import struct
import unittest

from racing.devtools.record import probe_shm, recording_blocks, with_max_bytes
from racing.sampler.decoders.maps.ac_structs import (
    AC_STRUCTS,
    ACC_STRUCTS,
    AccGraphics,
    AccPhysics,
    AccStatic,
    AcGraphics,
    AcPhysics,
    AcStatic,
    parse_block,
    wstr,
)


class AcStructLayoutTests(unittest.TestCase):
    """Sizes and offsets verified against AC 1.16.4 (sm 1.7) and ACC 1.7 (sm 1.9) recordings."""

    def test_struct_sizes(self) -> None:
        self.assertEqual(
            {k: ctypes.sizeof(v) for k, v in AC_STRUCTS.items()},
            {"physics": 712, "graphics": 360, "static": 684},
        )
        self.assertEqual(
            {k: ctypes.sizeof(v) for k, v in ACC_STRUCTS.items()},
            {"physics": 800, "graphics": 1588, "static": 820},
        )

    def test_key_offsets(self) -> None:
        self.assertEqual(AcPhysics.currentMaxRpm.offset, 588)
        self.assertEqual(AcPhysics.tyreTemp.offset, 696)
        self.assertEqual(AccPhysics.waterTemp.offset, 712)
        self.assertEqual(AcGraphics.normalizedCarPosition.offset, 248)
        self.assertEqual(AcGraphics.flag.offset, 268)
        self.assertEqual(AcGraphics.isInPitLane.offset, 276)
        self.assertEqual(AccGraphics.normalizedCarPosition.offset, 248)
        self.assertEqual(AccGraphics.activeCars.offset, 252)
        self.assertEqual(AccGraphics.flag.offset, 1224)
        self.assertEqual(AccGraphics.isInPitLane.offset, 1236)
        self.assertEqual(AccGraphics.isValidLap.offset, 1408)
        self.assertEqual(AccGraphics.GlobalYellow.offset, 1500)
        self.assertEqual(AccGraphics.currentTyreSet.offset, 1572)
        self.assertEqual(AcStatic.trackSPlineLength.offset, 520)
        self.assertEqual(AcStatic.PitWindowEnd.offset, 680)
        self.assertEqual(AccStatic.isOnline.offset, 684)

    def test_acc_extends_ac_where_prefix_compatible(self) -> None:
        self.assertTrue(issubclass(AccPhysics, AcPhysics))
        self.assertTrue(issubclass(AccStatic, AcStatic))
        self.assertFalse(issubclass(AccGraphics, AcGraphics))
        for name, *_ in AcGraphics._fields_[: [f[0] for f in AcGraphics._fields_].index("carCoordinates")]:
            self.assertEqual(getattr(AcGraphics, name).offset, getattr(AccGraphics, name).offset)

    def test_parse_block_pads_short_data_and_decodes_wstr(self) -> None:
        raw = bytearray(64)
        raw[0:8] = "1.7\x00".encode("utf-16-le")
        raw[30:42] = "1.16.4".encode("utf-16-le")
        st = parse_block(AcStatic, bytes(raw))
        self.assertEqual(wstr(st.smVersion), "1.7")
        self.assertEqual(wstr(st.acVersion), "1.16.4")
        self.assertEqual(st.maxRpm, 0)


class ShmRecorderTests(unittest.TestCase):
    def test_default_block_sizes_are_struct_sizes(self) -> None:
        def sizes(blocks):
            return {ch: spec.size for ch, spec in blocks.items()}

        self.assertEqual(sizes(recording_blocks("acc")), {"physics": 800, "graphics": 1588, "static": 820})
        self.assertEqual(sizes(recording_blocks("ac", app=False)), {"physics": 712, "graphics": 360, "static": 684})
        self.assertEqual(sizes(with_max_bytes(recording_blocks("acc"), 2048)), {ch: 2048 for ch in ("physics", "graphics", "static")})

    def test_probe_reports_found_missing_and_versions(self) -> None:
        static = bytearray(4096)
        static[0:6] = "1.9".encode("utf-16-le")
        static[30:36] = "1.7".encode("utf-16-le")
        physics = bytearray(4096)
        struct.pack_into("<i", physics, 0, 1540)
        blocks = recording_blocks("acc")
        data = {blocks["physics"].name: bytes(physics), blocks["static"].name: bytes(static)}
        report = probe_shm(blocks, reader=data.get)
        self.assertEqual(report["physics"]["int0"], 1540)
        self.assertEqual(report["physics"]["size"], 4096)
        self.assertFalse(report["graphics"]["found"])
        self.assertEqual((report["static"]["smVersion"], report["static"]["acVersion"]), ("1.9", "1.7"))


if __name__ == "__main__":
    unittest.main()
