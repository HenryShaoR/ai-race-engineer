vi.mock("./Chart", () => ({ Chart: () => null })); // uPlot needs a real browser
import { render, screen } from "@testing-library/react";
import { analyseLaps } from "../lib/laps";
import type { Lap, RaceEvent, SampleColumns } from "../lib/types";
import { LapTable } from "./SessionLaps";
import { eventSummary } from "./SessionRadio";
import { distanceAxis, overlayByDistance, runs, statusBands } from "../lib/traces";

const cols = (dist: (number | null)[], speed: number[]): SampleColumns => ({
  recorded_at: dist.map((_, i) => i), game_time_s: [], lap: [], total: dist.length, stride: 1,
  fields: { "own_car.lap_distance_m": dist, "own_car.speed_kph": speed },
});

const lap = (n: number, ms: number, extra: Partial<Lap> = {}): Lap => ({
  lap_number: n, lap_time_ms: ms, sector1_ms: 30000, sector2_ms: 30000, sector3_ms: ms - 60000, compound: "soft",
  fuel_start_kg: 10, fuel_end_kg: 9, is_valid: true, recorded_at: n, position_start: 2, position_end: 1, ...extra,
});

describe("session detail", () => {
  it("overlays two laps on one distance axis", () => {
    const { x, a, b } = overlayByDistance(cols([0, 100.4, null], [80, 200, 0]), cols([50, 100], [150, 210]), ["own_car.speed_kph"]);
    expect(x).toEqual([0, 50, 100]);
    expect(a["own_car.speed_kph"]).toEqual([80, null, 200]);
    expect(b["own_car.speed_kph"]).toEqual([null, 150, 210]);
  });

  it("keeps a band whole across the other lap's points on a shared axis", () => {
    // Lap A's DRS is open from 10 to 40; lap B's points (status null for lap A) sit in between.
    expect(runs([0, 10, 15, 20, 25, 40, 50], [0, 1, null, 1, null, 1, 0], 1)).toEqual([[10, 40]]);
  });

  it("puts laps end to end on a session distance axis", () => {
    const cols = { recorded_at: [1, 2, 3, 4], game_time_s: [], lap: [2, 2, 3, null], total: 4, stride: 1,
                   fields: { lap_distance_m: [100, 900, 50, 10] } };
    expect(distanceAxis(cols, 1000, true)).toEqual({ x: [100, 900, 1050], rows: [0, 1, 2] });
    expect(distanceAxis(cols, 1000, false)).toEqual({ x: [10, 50, 100, 900], rows: [3, 2, 0, 1] });
  });

  it("turns status bits into shaded runs", () => {
    const x = [0, 10, 20, 30, 40, 50];
    const status = [0, 1, 1, 0, 1 | 4, 4];
    expect(runs(x, status, 1)).toEqual([[10, 20], [40, 40]]);
    expect(runs(x, status, 4)).toEqual([[40, 50]]);
    const bands = statusBands(x, status, "top");
    expect(bands.map((band) => [band.from, band.to, band.half])).toEqual([[40, 50, "top"], [10, 20, "top"], [40, 40, "top"]]);
  });

  it("summarises an event from its scalar payload values", () => {
    const ev = { payload: { from_position: 4, to_position: 3, margin: 1.234, nested: { a: 1 } } } as unknown as RaceEvent;
    expect(eventSummary(ev)).toBe("from position 4 · to position 3 · margin 1.23");
  });

  it("marks the best lap and strikes invalid ones", () => {
    render(<LapTable analysis={analyseLaps([lap(1, 91000), lap(2, 90000), lap(3, 89000, { is_valid: false })])} />);
    expect(screen.getByText("1:30.000").className).toBe("best");
    expect(screen.getByText("1:29.000").className).toBe("invalid");
    expect(screen.getByText("+1.000")).toBeTruthy();
    expect(screen.getByText("1 · Soft")).toBeTruthy();
  });
});
