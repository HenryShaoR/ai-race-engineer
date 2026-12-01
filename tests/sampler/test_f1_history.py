"""F1 session history packets: each car's best lap and sectors, onto its standings entry."""

from __future__ import annotations

from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.games.f1.f1_25 import F1_25_SPEC, F1_HEADER_STRUCT
from racing.sampler.games.f1.history import HEADER_SIZE, PACKET_SIZE, BestTimes, CarBests, parse_session_history
from tests.support.f1_packets import F1_25_PACKETS

LAPS = [(95_000, 30_500, 34_000, 30_500), (93_900, 29_800, 33_900, 30_200), (0, 61_234, 0, 0)]


def test_reads_the_laps_the_packet_names_as_the_bests() -> None:
    packet = F1_25_PACKETS.pack_session_history_packet(car_index=3, laps=LAPS[:2], best_lap=2, best_sector_laps=(2, 2, 2))
    assert len(packet) == PACKET_SIZE == 1460 and HEADER_SIZE == F1_HEADER_STRUCT.size
    assert parse_session_history(packet) == CarBests(3, 93_900, (29_800, 33_900, 30_200))
    mixed = F1_25_PACKETS.pack_session_history_packet(car_index=0, laps=LAPS[:2], best_lap=2, best_sector_laps=(2, 1, 2))
    assert parse_session_history(mixed).best_sectors_ms == (29_800, 34_000, 30_200)


def test_minutes_unset_and_out_of_range_laps() -> None:
    slow = F1_25_PACKETS.pack_session_history_packet(car_index=1, laps=LAPS, best_lap=0, best_sector_laps=(3, 3, 9))
    # S1 over a minute combines its parts; a zero time and a lap the packet does not hold are unknown.
    assert parse_session_history(slow) == CarBests(1, None, (61_234, None, None))


def test_bests_are_kept_per_car_and_cleared_by_a_new_session() -> None:
    bests = BestTimes()
    bests.record(1, CarBests(0, 90_000, (30_000, 30_000, 30_000)))
    bests.record(1, CarBests(1, 91_000, (31_000, 30_000, 30_000)))
    assert bests.get(0) and bests.get(1)
    bests.record(2, CarBests(1, 92_000, (31_000, 31_000, 30_000)))
    assert bests.get(0) is None and bests.get(1).best_lap_ms == 92_000


def test_standings_entries_carry_each_cars_bests() -> None:
    decoder = F1_25_SPEC.build_decoder()
    lap_data = F1_25_PACKETS.pack_lap_data_packet(
        session_uid=7, cars={0: {"position": 1, "current_lap": 3}, 1: {"position": 2, "current_lap": 3}})
    histories = [
        F1_25_PACKETS.pack_session_history_packet(session_uid=7, car_index=0, laps=LAPS[:2], best_lap=2,
                                                  best_sector_laps=(2, 2, 2)),
        F1_25_PACKETS.pack_session_history_packet(session_uid=7, car_index=1, laps=LAPS[:2], best_lap=1,
                                                  best_sector_laps=(1, 1, 1)),
    ]
    frame = None
    # One car per packet, as the game sends them; the second as an older recording names its slot.
    for seq, (history, channel) in enumerate(zip(histories, ["f1.session_history", "f1.packet_11"]), start=1):
        slots = {
            "f1.lap_data": RawSlot("f1.lap_data", lap_data, 10.0, 1),
            channel: RawSlot(channel, history, 10.0 + seq, seq + 1),
        }
        frame = decoder.decode(RawSnapshot(timestamp_s=10.0 + seq, slots=slots))
    by_car = {e.car_index: e for e in frame.standings.entries}
    assert by_car[0].best_lap_ms == 93_900 and by_car[0].best_sectors_ms == (29_800, 33_900, 30_200)
    assert by_car[1].best_lap_ms == 95_000 and by_car[1].best_sectors_ms == (30_500, 34_000, 30_500)
    assert frame.standings.to_dict()["entries"][0]["best_sectors_ms"] == [29_800, 33_900, 30_200]
