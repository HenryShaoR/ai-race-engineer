# Shared-memory layout written by the AiRaceEngineer AC app and read by the sampler.
#
# Runs inside Assetto Corsa's embedded Python 3.3, which has struct and mmap built in but no
# ctypes (_ctypes.pyd is not shipped with AC), so the layout is described with struct formats.
# Keep the syntax 3.3-compatible (no f-strings, no annotations). The sampler keeps a ctypes copy
# (racing.sampler.decoders.maps.ac_structs.AcAppBlock); a test checks the offsets match.

import struct

BLOCK_NAME = "acpmf_airaceengineer"  # opened by the sampler as Local\acpmf_airaceengineer
BLOCK_VERSION = 1
MAX_CARS = 64

# Header: version, sequence (seqlock: odd while writing), numCars, focusedCar
HEADER = struct.Struct("<4i")
SEQUENCE_OFFSET = 4

# Per car, in order (little-endian, 4-byte aligned, no padding needed):
CAR_FIELDS = (
    ("carId", "i"),
    ("driverName", "64s"),  # UTF-8, NUL padded
    ("carModel", "64s"),
    ("lapCount", "i"),  # completed laps
    ("currentLapMs", "i"),
    ("lastLapMs", "i"),
    ("bestLapMs", "i"),
    ("lapInvalid", "B"),
    ("inPitline", "B"),
    ("inPit", "B"),
    ("connected", "B"),
    ("leaderboardPos", "i"),
    ("realtimePos", "i"),
    ("spline", "f"),  # normalised 0..1
    ("speedMs", "f"),
    ("world", "3f"),
)
CAR = struct.Struct("<" + "".join(fmt for _name, fmt in CAR_FIELDS))
BLOCK_SIZE = HEADER.size + MAX_CARS * CAR.size


def car_offset(index):
    return HEADER.size + index * CAR.size
