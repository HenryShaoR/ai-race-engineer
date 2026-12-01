import { PRESETS } from "../components/SessionTelemetry";
import { compareLaps, curve } from "./compare";
import type { SampleColumns } from "./types";

vi.mock("../components/Chart", () => ({ Chart: () => null })); // uPlot needs a real browser

const cols = (fields: Record<string, (number | null)[]>): SampleColumns => ({
  recorded_at: (Object.values(fields)[0] ?? []).map((_, i) => i), game_time_s: [], lap: [], total: 0, stride: 1, fields,
});

describe("lap comparison", () => {
  it("averages fields and measures from the lap start", () => {
    const wear = cols({ a: [10, 11, null], b: [20, 23, 24] });
    expect(curve(wear, { title: "", fields: ["a", "b"], fromLapStart: "gained" })).toEqual([0, 2, 9]);
    const fuel = cols({ f: [null, 50, 49.5, 49] });
    expect(curve(fuel, { title: "", fields: ["f"], fromLapStart: "used" })).toEqual([null, 0, 0.5, 1]);
    expect(curve(cols({ j: [2e6] }), { title: "", fields: ["j"], map: (v) => v / 1e6 })).toEqual([2]);
  });

  it("puts both laps on one distance axis with their status", () => {
    const a = cols({ lap_distance_m: [0, 100], speed_kph: [100, 200], status: [0, 1] });
    const b = cols({ lap_distance_m: [50, 100], speed_kph: [150, 210], status: [2, 0] });
    const cmp = compareLaps(a, b, [{ title: "Speed", fields: ["speed_kph"] }]);
    expect(cmp.x).toEqual([0, 50, 100]);
    expect(cmp.charts[0].a).toEqual([100, null, 200]);
    expect(cmp.charts[0].b).toEqual([null, 150, 210]);
    expect(cmp.statusA).toEqual([0, null, 1]);
    expect(cmp.statusB).toEqual([null, 2, 0]);
  });

  it("reads the samples' own_car.lap_distance_m too", () => {
    const a = cols({ "own_car.lap_distance_m": [10], "fuel.fuel_in_tank_kg": [5] });
    expect(compareLaps(a, a, [{ title: "Fuel", fields: ["fuel.fuel_in_tank_kg"] }]).x).toEqual([10]);
  });

  it("compares temperatures, pressures and brakes per corner, as they are", () => {
    for (const key of ["temps", "pressures", "brakes"] as const) {
      expect(PRESETS[key].compare.map((c) => c.title.slice(0, 2))).toEqual(["FL", "FR", "RL", "RR"]);
    }
    const lap = (fl: number, rr: number) => cols({
      "own_car.lap_distance_m": [0, 100],
      "tyres.fl.surface_temp_c": [fl, fl + 2], "tyres.fr.surface_temp_c": [90, 90],
      "tyres.rl.surface_temp_c": [90, 90], "tyres.rr.surface_temp_c": [rr, rr + 4],
    });
    const cmp = compareLaps(lap(80, 100), lap(85, 95), PRESETS.temps.compare);
    expect(cmp.charts[0].a).toEqual([80, 82]); // FL, not the average of the four
    expect(cmp.charts[0].b).toEqual([85, 87]);
    expect(cmp.charts[3].a).toEqual([100, 104]);
    expect(cmp.charts[3].b).toEqual([95, 99]);
  });
});
