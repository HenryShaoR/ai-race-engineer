import { render, screen } from "@testing-library/react";
import type { TyreCorner, TyresDomain } from "../lib/types";
import { initialState, useLive } from "../stores/live";
import { TyresCard } from "./Dashboard";

vi.mock("../components/TimeSeries", () => ({ TimeSeries: () => null })); // uPlot needs a real canvas

const corner = (compound: string | null, wear = 20): TyreCorner => ({
  wear_pct: wear, surface_temp_c: 80, inner_temp_c: null, pressure_psi: 24, brake_temp_c: null, compound,
});

function showTyres(tyres: TyresDomain) {
  useLive.setState({ ...initialState, domains: { tyres } });
  return render(<TyresCard />);
}

describe("tyres card", () => {
  afterEach(() => useLive.setState(initialState));

  it("names a mixed set's compound on each corner", () => {
    const { container } = showTyres({
      compound: "FL Soft, FR Soft, RL Medium, RR Hard", visual_compound: null, age_laps: 4,
      fl: corner("Soft"), fr: corner("Soft"), rl: corner("Medium"), rr: corner("Hard"),
    });
    const labels = [...container.querySelectorAll(".tyre-compound")].map((el) => el.textContent);
    expect(labels).toEqual(["Soft", "Soft", "Medium", "Hard"]);
    expect(screen.getByText("mixed · 4 laps")).toBeTruthy();
    expect(screen.queryByText(/FL Soft/)).toBeNull(); // not the combined name in the corner of the card
  });

  it("names one compound for the whole set otherwise", () => {
    const { container } = showTyres({
      compound: "Soft", visual_compound: null, age_laps: 2,
      fl: corner("Soft"), fr: corner("Soft"), rl: corner("Soft"), rr: corner(null),
    });
    expect(container.querySelectorAll(".tyre-compound")).toHaveLength(0);
    expect(screen.getByText("Soft · 2 laps")).toBeTruthy();
  });
});
