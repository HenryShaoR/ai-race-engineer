import { render, screen, waitFor } from "@testing-library/react";
import { SessionDebrief } from "./SessionDebrief";

const fetchMock = vi.fn();
beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

describe("SessionDebrief", () => {
  it("shows the headline of the engineer's end-of-session summary", async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ available: true, reason: null, data: {
      position_and_gaps: { position: 1, gap_behind_s: 19.77, car_behind: { driver_name: "EJ Drifts" } },
      tyres: { compound: "soft", age_laps: 5, wear_summary: { max_wear_corner: "rl", max_wear_pct: 10 } },
      fuel: { fuel_in_tank_kg: 5.87, burn_per_lap_kg: 1.606 },
      strategy: { pit_stops: 0, wing_damage_fr_pct: 17 },
      conditions: { weather_condition: "clear", air_temp_c: 24, track_temp_c: 30 },
    } })));
    render(<SessionDebrief sid={1} />);
    await waitFor(() => expect(screen.getByText("P1")).toBeTruthy());
    expect(screen.getByText("EJ Drifts · 19.8 s")).toBeTruthy();
    expect(screen.getByText("RL 10%")).toBeTruthy();
    expect(screen.getByText("front-right wing 17%")).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledWith("/api/sessions/1/summary", expect.anything());
  });

  it("says why when there is no summary", async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ available: false, data: null, reason: "Session metadata is unavailable" })));
    render(<SessionDebrief sid={2} />);
    await waitFor(() => expect(screen.getByText("Session metadata is unavailable")).toBeTruthy());
  });
});
