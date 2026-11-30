import { render, screen } from "@testing-library/react";
import type { DriverStanding } from "../lib/types";
import { outlineGeometry, ringPoint, TrackMap } from "./TrackMap";

// A 100 x 50 m rectangle driven from its top-left corner: [x, z] every 10 m, as the outline endpoint sends it.
function rectangle(): [number, number][] {
  const pts: [number, number][] = [];
  for (let x = 0; x < 100; x += 10) pts.push([x, 0]);
  for (let z = 0; z < 50; z += 10) pts.push([100, z]);
  for (let x = 100; x > 0; x -= 10) pts.push([x, 50]);
  for (let z = 50; z >= 0; z -= 10) pts.push([0, z]);
  return pts;
}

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

  it("fits the outline to the map without stretching it, z downward", () => {
    const geo = outlineGeometry(rectangle());
    const [x0, y0] = geo.point(0);
    const [xq, yq] = geo.point(10 / 30); // 100 m of the 300 m lap: the top-right corner
    const [xh, yh] = geo.point(18 / 30); // 180 m: along the bottom, heading back
    expect(xq - x0).toBeCloseTo(212); // the long side fills the map (240 less the margins)
    expect(yq).toBeCloseTo(y0);
    expect(yh).toBeGreaterThan(y0); // z grows downward
    expect(xh).toBeLessThan(xq);
    expect(geo.normal[0]).toBeCloseTo(0); // across a horizontal start straight
  });

  it("draws a flag zone across the start line as one piece", () => {
    const geo = outlineGeometry(rectangle());
    const path = geo.segment(0.9, 0.1);
    const [sx, sy] = geo.point(0);
    expect(path).toContain(`${sx.toFixed(1)} ${sy.toFixed(1)}`);
    expect(path.split(" L ").length).toBeGreaterThan(5);
  });

  it("puts the cars on the real outline when there is one", () => {
    const standings = { player_car_index: 0, entries: [car(0, 1, 100)] };
    const outline = { game_id: "f1_25", track: "x", session_id: 1, lap_number: 3, lap_time_ms: 1, length_m: 300, step_m: 10,
                      points: rectangle() };
    const { container } = render(<TrackMap standings={standings} trackLengthM={300} outline={outline} />);
    const dot = container.querySelector("g circle") as SVGCircleElement;
    const [x, y] = outlineGeometry(rectangle()).point(100 / 300);
    expect(Number(dot.getAttribute("cx"))).toBeCloseTo(x);
    expect(Number(dot.getAttribute("cy"))).toBeCloseTo(y);
  });

  it("explains when there is nothing to draw", () => {
    render(<TrackMap standings={undefined} trackLengthM={4000} />);
    expect(screen.getByText(/needs the track length/)).toBeTruthy();
  });
});
