import { analyseLaps, racePaceMs } from "./laps";
import type { Lap } from "./types";

const lap = (n: number, ms: number | null, extra: Partial<Lap> = {}): Lap => ({
  lap_number: n, lap_time_ms: ms, sector1_ms: ms ? ms / 3 : null, sector2_ms: ms ? ms / 3 : null,
  sector3_ms: ms ? ms / 3 : null, compound: "soft", fuel_start_kg: 50 - n, fuel_end_kg: 49 - n,
  is_valid: true, recorded_at: n, position_start: 3, position_end: 3, ...extra,
});

describe("analyseLaps", () => {
  it("finds the best valid lap and sectors, ignoring invalid ones", () => {
    const a = analyseLaps([lap(1, 92000), lap(2, 89000, { is_valid: false }), lap(3, 90000)]);
    expect(a.bestLapMs).toBe(90000);
    expect(a.bestSectors[0]).toBe(30000);
    expect(a.rows.map((r) => r.delta_ms)).toEqual([2000, null, 0]);
    expect(a.rows.map((r) => r.best)).toEqual([false, false, true]);
  });

  it("splits stints on a compound change and skips refuels in fuel used", () => {
    const a = analyseLaps([lap(1, 90000), lap(2, 95000, { fuel_end_kg: 80 }), lap(3, 91000, { compound: "medium" })]);
    expect(a.stints).toEqual([{ stint: 1, compound: "soft", laps: 2 }, { stint: 2, compound: "medium", laps: 1 }]);
    expect(a.rows.map((r) => r.fuel_used_kg)).toEqual([1, null, 1]);
  });

  it("race pace leaves out laps slower than 107 % of the best", () => {
    const a = analyseLaps([lap(1, 90000), lap(2, 92000), lap(3, 120000)]);
    expect(racePaceMs(a.rows)).toBe(91000);
    expect(racePaceMs(analyseLaps([lap(1, null)]).rows)).toBeNull();
  });
});
