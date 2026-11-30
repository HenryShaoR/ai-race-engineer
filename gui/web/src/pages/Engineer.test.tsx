import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { AgentDecision, AgentStatus } from "../lib/types";
import { initialState, useLive } from "../stores/live";
import { Engineer } from "./Engineer";

vi.mock("../components/ToolRunner", () => ({ ToolRunner: () => null })); // tested on its own

const status = (over: Partial<AgentStatus> = {}): AgentStatus => ({
  updated_at: Date.now() / 1000, pid: 1, running: true, backend: "TurnBasedBackend", provider: "openai", model: "gpt-x",
  game_id: "f1_25", session_id: 1, speaking: null, queued: 0,
  ptt: { source: "keyboard", held: false, recording: false, level_dbfs: -50, ambient_dbfs: -60, min_rms_dbfs: -45, max_gate_dbfs: -26 },
  policy: { decisions: 3, dropped_expired: 0, dropped_duplicate: 1, dropped_throttled: 0 }, turns: 2,
  callout_clips: ["yellow_flag", "green_flag"], ...over,
});

const decision = (id: number, action: AgentDecision["action"], event_type: string): AgentDecision => ({
  id, session_id: 1, event_id: id, event_type, lap: 2, created_at: 1000 + id, action, reason: "because",
});

const stoppedAgent = { name: "agent" as const, state: "stopped" as const, pid: null, exit_code: null, started_at: null, argv: [] };

const fetchMock = vi.fn();

beforeEach(() => {
  useLive.setState({ ...initialState });
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

describe("Engineer", () => {
  it("says when the engineer is stopped; callouts then play through racing-ptt", async () => {
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/api/voice/callouts") {
        return new Response(JSON.stringify({ items: [{ clip: "yellow_flag", event_type: "yellow_flag", phrase: "Yellow flag.", recorded: true }] }));
      }
      if (init?.method === "POST") return new Response(JSON.stringify({ clip: "yellow_flag", duration_ms: 900 }));
      return new Response(JSON.stringify({ reading: null, error: null }));
    });
    useLive.setState({ agentStatus: status({ running: false }), procs: { agent: stoppedAgent } });
    render(<Engineer />);
    expect(screen.getByText("stopped")).toBeTruthy();
    expect((screen.getByLabelText("Words to say") as HTMLInputElement).disabled).toBe(true); // needs the engineer
    fireEvent.click(await screen.findByText("Yellow flag"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith("/api/voice/play-callout", expect.objectContaining({ method: "POST" })));
  });

  it("says text in the engineer's voice while it runs", async () => {
    fetchMock.mockImplementation(async (_url: string, init?: RequestInit) => {
      if (init?.method === "POST") return new Response(JSON.stringify({ id: 9 }));
      return new Response(JSON.stringify({ id: 9, kind: "say", status: "done", result: { text_out: "Radio check." } }));
    });
    useLive.setState({ agentStatus: status() });
    render(<Engineer />);
    fireEvent.change(screen.getByLabelText("Words to say"), { target: { value: "Radio check." } });
    fireEvent.click(screen.getByText("Say it"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith("/api/agent/commands/9", expect.anything()));
    expect(JSON.parse(String(fetchMock.mock.calls[0][1].body))).toEqual({ kind: "say", payload: { text: "Radio check." } });
  });

  it("reads the microphone itself while the engineer is stopped", async () => {
    fetchMock.mockImplementation(async (url: string) => new Response(JSON.stringify(url === "/api/voice/callouts" ? { items: [] } : {
      reading: { level_dbfs: -52.5, ambient_dbfs: -70, min_rms_dbfs: -45, max_gate_dbfs: -26 }, error: null,
    })));
    useLive.setState({ agentStatus: status({ running: false }), procs: { agent: stoppedAgent } });
    render(<Engineer />);
    await waitFor(() => expect(screen.getByRole("meter").getAttribute("aria-valuenow")).toBe("-52.5"));
    expect(fetchMock).toHaveBeenCalledWith("/api/voice/meter", expect.anything());
  });

  it("waits to know whether the engineer is running before opening the microphone", () => {
    useLive.setState({ agentStatus: null }); // before the first live message
    render(<Engineer />);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not open the microphone while the engineer has it", () => {
    useLive.setState({ agentStatus: status() });
    render(<Engineer />);
    expect(fetchMock).not.toHaveBeenCalledWith("/api/voice/meter", expect.anything());
    expect(screen.getByRole("meter").getAttribute("aria-valuenow")).toBe("-50");
  });

  it("flags an engineer that stopped reporting as not responding", () => {
    useLive.setState({ agentStatus: status({ updated_at: Date.now() / 1000 - 10 }) });
    render(<Engineer />);
    expect(screen.getByText("not responding")).toBeTruthy();
  });

  it("filters the decisions by action", () => {
    useLive.setState({
      agentStatus: status(),
      decisions: [decision(1, "speak_fixed", "yellow_flag"), decision(2, "drop", "lap_completed")],
    });
    render(<Engineer />);
    expect(screen.getAllByText("Lap completed").length).toBeGreaterThan(0);
    fireEvent.change(screen.getByLabelText("Action"), { target: { value: "spoken" } });
    expect(screen.queryByText("dropped")).toBeNull();
    expect(screen.getByText("callout")).toBeTruthy();
  });

  it("shows what the engineer said about an event", () => {
    useLive.setState({
      agentStatus: status(),
      decisions: [decision(4, "speak_fixed", "yellow_flag")],
      turns: [{ id: 1, session_id: 1, created_at: 1004, lap: 2, turn_kind: "fixed_callout", provider: null, model: null,
                text_in: "[callout:yellow_flag]", text_out: "Yellow flag, sector two.", tool_calls: [], cancelled: false,
                latency_ms: {}, event_id: 4 }],
    });
    render(<Engineer />);
    expect(screen.getAllByText("Yellow flag, sector two.").length).toBeGreaterThan(0);
    expect(screen.getByRole("table").textContent).toContain("Yellow flag, sector two.");
  });

  it("sends a typed message and waits for the engineer to answer it", async () => {
    fetchMock.mockImplementation(async (_url: string, init?: RequestInit) => {
      if (init?.method === "POST") return new Response(JSON.stringify({ id: 5 }), { status: 200 });
      return new Response(JSON.stringify({ id: 5, kind: "text_message", status: "done", result: { text_out: "Copy" } }));
    });
    useLive.setState({ agentStatus: status() });
    render(<Engineer />);
    const input = screen.getByLabelText("Message to the engineer");
    fireEvent.change(input, { target: { value: "Box this lap?" } });
    fireEvent.click(screen.getByText("Send"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith("/api/agent/commands/5", expect.anything()));
    const body = JSON.parse(String(fetchMock.mock.calls[0][1].body));
    expect(body).toEqual({ kind: "text_message", payload: { text: "Box this lap?" } });
    expect((input as HTMLInputElement).value).toBe("");
  });

  it("shows why a command was refused", async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ error: "The engineer is not running" }), { status: 409 }));
    useLive.setState({ agentStatus: status() });
    render(<Engineer />);
    fireEvent.click(screen.getByText("Stop speaking"));
    await waitFor(() => expect(screen.getByText("The engineer is not running")).toBeTruthy());
  });
});
