import { render, screen } from "@testing-library/react";
import type { DriverStanding } from "../lib/types";
import { ringPoint, TrackMap } from "./TrackMap";

const car = (i: number, pos: number, dist: number | null, extra: Partial<DriverStanding> = {}): DriverStanding => ({
  car_index: i, driver_name: `D${i}`, position: pos, current_lap: 3, lap_distance_m: dist, last_lap_ms: null,
  best_lap_ms: null, gap_to_leader_s: null, gap_to_car_ahead_s: null, in_pits: false, tyre_compound: null,
  pit_stops: null, ...extra,
});

describe("TrackMap", () => {
  it("puts the start at the top and a quarter lap at the right", () => {
    const [x0, y0] = ringPoint(0);
    const [x1, y1] = ringPoint(0.25);
    expect(x0).toBeCloseTo(120);
    expect(y0).toBeLessThan(120);
    expect(x1).toBeGreaterThan(120);
    expect(y1).toBeCloseTo(120);
  });

  it("draws a dot per car on track and counts the ones in the pits", () => {
    const standings = { player_car_index: 1, entries: [car(0, 1, 1000), car(1, 2, 900), car(2, 3, 0, { in_pits: true })] };
    const { container } = render(<TrackMap standings={standings} trackLengthM={4000} />);
    expect(container.querySelectorAll("g")).toHaveLength(2);
    expect(screen.getByText("1 in the pits")).toBeTruthy();
  });

  it("draws the pit rejoin ghost with its position", () => {
    const standings = { player_car_index: 0, entries: [car(0, 4, 1000)] };
    render(<TrackMap standings={standings} trackLengthM={4000} ghost={{ distanceM: 3500, label: "P7" }} />);
    expect(screen.getByText("P7")).toBeTruthy();
  });

  it("explains when there is nothing to draw", () => {
    render(<TrackMap standings={undefined} trackLengthM={4000} />);
    expect(screen.getByText(/needs the track length/)).toBeTruthy();
  });
});
