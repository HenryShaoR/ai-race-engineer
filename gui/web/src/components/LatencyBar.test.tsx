import { render, screen } from "@testing-library/react";
import { LatencyBar, latencyStages } from "./LatencyBar";

describe("LatencyBar", () => {
  it("splits a driver turn into its stages, each measured from the start", () => {
    const stages = latencyStages({ stt_ms: 400, llm_first_token_ms: 1200, first_audio_ms: 1500, total_ms: 4000, tool_ms: 300 });
    expect(stages.map((s) => [s.label.split(" ")[0], s.from, s.to])).toEqual([
      ["Speech", 0, 400], ["Thinking", 400, 1200], ["Voice", 1200, 1500], ["Speaking", 1500, 4000],
    ]);
  });

  it("skips what a turn did not record (a realtime turn has no speech to text)", () => {
    expect(latencyStages({ first_audio_ms: 900, total_ms: 2500 }).map((s) => s.label.split(" ")[0])).toEqual(["Voice", "Speaking"]);
    expect(latencyStages({})).toEqual([]);
  });

  it("shows the bar with the headline numbers", () => {
    render(<LatencyBar latency={{ first_audio_ms: 900, total_ms: 2500, tool_ms: 120 }} />);
    expect(screen.getByText("first sound 900 ms · total 2.5 s · tools 120 ms")).toBeTruthy();
  });
});
