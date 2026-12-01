import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { Playback } from "./Playback";

vi.mock("../components/TimeSeries", () => ({ TimeSeries: () => null })); // uPlot needs a real canvas

const detail = {
  id: 7, session_uid: "u", game_id: "f1_25", track: "Monza", session_type: "race", started_at: 100, ended_at: 200,
  lap_count: 1, best_lap_ms: null, event_count: 0, turn_count: 0, capabilities: {}, state: null,
};
const frames = Array.from({ length: 21 }, (_, i) => ({
  t: 100 + i * 5, domains: { own_car: { speed_kph: 100 + i, current_lap: 1, lap_distance_m: i * 100 } },
}));

/** The speed stat, whose number and unit are separate elements. */
const speed = (text: string) => screen.getByText((_, el) => el?.className === "stat-value" && el.textContent === text);

const fetchMock = vi.fn();
beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (url: string) => {
    const body = url.includes("/frames") ? { frames, first: 100, last: 200, count: frames.length }
      : url.includes("/timeline") ? { items: [] }
      : url.includes("/laps") ? { items: [] }
      : url.startsWith("/api/sessions/7") ? detail
      : {};
    return new Response(JSON.stringify(body), { status: url.startsWith("/api/tracks") ? 404 : 200 });
  });
  vi.stubGlobal("fetch", fetchMock);
});

function renderPlayback() {
  return render(
    <MemoryRouter initialEntries={["/sessions/7/playback"]}>
      <Routes><Route path="/sessions/:sid/playback" element={<Playback />} /></Routes>
    </MemoryRouter>,
  );
}

describe("Playback", () => {
  it("shows the session at the start, then wherever the progress bar is moved", async () => {
    renderPlayback();
    await waitFor(() => expect(speed("100 km/h")).toBeTruthy());
    expect(screen.getByText("0:00 / 1:40")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Playback position"), { target: { value: "152" } });
    await waitFor(() => expect(speed("110 km/h")).toBeTruthy()); // the frame at 150 s
    expect(screen.getByText("0:52 / 1:40")).toBeTruthy();
  });

  it("plays at the chosen speed and stops at the end", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderPlayback();
      await waitFor(() => expect(screen.getByRole("button", { name: "Play" })).toBeTruthy());
      fireEvent.change(screen.getByLabelText("Playback speed"), { target: { value: "16" } });
      fireEvent.click(screen.getByRole("button", { name: "Play" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(8000); }); // 8 s at 16x covers the 100 s session
      await waitFor(() => expect(screen.getByRole("button", { name: "Replay" })).toBeTruthy());
      expect(speed("120 km/h")).toBeTruthy(); // the last frame
    } finally {
      vi.useRealTimers();
    }
  });
});
