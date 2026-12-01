import { bestSectors, lapSectors, liveSectors, personalBests } from "./sectors";
import type { Lap, OwnCarDomain } from "./types";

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
