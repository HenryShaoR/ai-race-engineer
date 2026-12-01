import { bestSectors, lapSectors, liveSectors, personalBests, sectorMarks, sessionBestSectors } from "./sectors";
import type { DriverStanding, Lap, OwnCarDomain, StandingsDomain } from "./types";

const car = (sector: number, now: number, s1: number | null, s2: number | null) =>
  ({ sector, current_lap_time_ms: now, sector1_time_ms: s1, sector2_time_ms: s2 }) as OwnCarDomain;

describe("liveSectors", () => {
  it("counts the current sector up and fixes the finished ones", () => {
    expect(liveSectors(car(1, 12000, null, null))).toEqual([
      { ms: 12000, running: true }, { ms: null, running: false }, { ms: null, running: false }]);
    expect(liveSectors(car(2, 40000, 30000, null))).toEqual([
      { ms: 30000, running: false }, { ms: 10000, running: true }, { ms: null, running: false }]);
    expect(liveSectors(car(3, 70000, 30000, 25000))).toEqual([
      { ms: 30000, running: false }, { ms: 25000, running: false }, { ms: 15000, running: true }]);
  });

  it("ignores stale splits from the previous lap while in sector 1", () => {
    expect(liveSectors(car(1, 500, 30000, 25000))[0]).toEqual({ ms: 500, running: true });
    expect(liveSectors(car(1, 500, 30000, 25000))[1].ms).toBeNull();
  });

  it("is empty without data", () => {
    expect(liveSectors(undefined).map((s) => s.ms)).toEqual([null, null, null]);
    expect(lapSectors(undefined)).toEqual([null, null, null]);
    expect(lapSectors({ sector1_ms: 1, sector2_ms: 2, sector3_ms: 3 } as Lap)).toEqual([1, 2, 3]);
  });
});

describe("personal best sectors", () => {
  const lap = (n: number, s: [number | null, number | null, number | null], is_valid = true) =>
    ({ lap_number: n, sector1_ms: s[0], sector2_ms: s[1], sector3_ms: s[2], is_valid }) as Lap;

  it("takes each sector's best from valid laps only", () => {
    expect(bestSectors([lap(1, [30000, 31000, null]), lap(2, [29000, 32000, 28000]), lap(3, [1000, 1000, 1000], false)]))
      .toEqual([29000, 31000, 28000]);
    expect(bestSectors([])).toEqual([null, null, null]);
  });

  it("marks finished sectors that match or beat the earlier best", () => {
    expect(personalBests([29000, 31500, null], [29500, 31000, 28000], true)).toEqual([true, false, false]);
    expect(personalBests([29500, 31000, 28000], [29500, 31000, 28000], true)).toEqual([true, true, true]); // equal counts
    expect(personalBests([30000, null, null], [null, null, null], true)).toEqual([true, false, false]); // the first one
    expect(personalBests([1000, 1000, 1000], [29500, 31000, 28000], false)).toEqual([false, false, false]); // invalid lap
  });
});

describe("session best sectors", () => {
  const car = (i: number, best: (number | null)[] | null) => ({ car_index: i, best_sectors_ms: best }) as DriverStanding;
  const standings = (...entries: DriverStanding[]): StandingsDomain => ({ player_car_index: 0, entries });

  it("takes each sector's fastest across the cars that report one", () => {
    expect(sessionBestSectors(standings(car(0, [28684, 38410, null]), car(1, [30215, 38000, 23538]), car(2, null))))
      .toEqual([28684, 38000, 23538]);
    expect(sessionBestSectors(standings(car(0, null)))).toEqual([null, null, null]);
    expect(sessionBestSectors(undefined)).toEqual([null, null, null]);
  });

  it("marks purple for the session's best, green for a personal best only", () => {
    const session = [28684, 38000, 21637];
    // S1 is the session best; S2 a personal best but not the session's; S3 differs by the history's rounding.
    expect(sectorMarks([28684, 38410, 21638], [29000, 39000, 22000], session, true)).toEqual(["sb", "pb", "sb"]);
    expect(sectorMarks([28700, 39500, null], [28600, 39000, 22000], session, true)).toEqual([null, null, null]);
    expect(sectorMarks([28000, 37000, 21000], [29000, 39000, 22000], session, false)).toEqual([null, null, null]);
    // A sector the lap being driven has since beaten loses its colour; an equal one keeps it.
    expect(sectorMarks([28684, 38410, 21638], [29000, 39000, 22000], session, true, [28500, 38410, null]))
      .toEqual([null, "pb", "sb"]);
    // Beaten by 1 ms is beaten: the rounding allowance is only for the game's own history.
    expect(sectorMarks([28684, 38410, 21638], [29000, 39000, 22000], session, true, [28683, null, null])[0]).toBeNull();
    // Games without every car's sectors: green only.
    expect(sectorMarks([28000, 39500, null], [29000, 39000, null], [null, null, null], true)).toEqual(["pb", null, null]);
  });
});
