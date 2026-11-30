import type { AgentDecision, AgentStatus, DomainRow, RaceEvent, ServerMessage, SessionRow } from "../lib/types";
import { agentHealth, initialState, isSessionLive, type LiveState, MAX_EVENTS, reduce } from "./live";

const session = (id: number): SessionRow => ({
  id, session_uid: `uid${id}`, game_id: "f1", track: "monza", session_type: "race", started_at: 1, ended_at: null,
});
const row = (domain: DomainRow["domain"], payload: unknown, seq = 1): DomainRow => ({ domain, payload, updated_at: 10, seq });
const event = (id: number): RaceEvent => ({
  id, session_id: 1, type: "low_fuel", priority: 1, lap: 2, created_at: 5, valid_until: null, payload: {}, critical: false,
});

function apply(state: LiveState, ...messages: ServerMessage[]): LiveState {
  return messages.reduce((s, msg) => ({ ...s, ...reduce(s, msg) }), state);
}

const hello: ServerMessage = {
  t: "hello", db_profile: "live", processes: [], session: session(1), heartbeat: null,
  domains: { own_car: row("own_car", { speed_kph: 100 }) }, events: [event(1)], turns: [],
};

describe("live reducer", () => {
  it("starts from the hello snapshot and merges state updates", () => {
    const state = apply(initialState, hello, { t: "state", sid: 1, domains: { fuel: row("fuel", { fuel_in_tank_kg: 9 }) } });
    expect(state.domains.own_car?.speed_kph).toBe(100);
    expect(state.domains.fuel?.fuel_in_tank_kg).toBe(9);
    expect(state.session?.id).toBe(1);
  });

  it("keeps untouched domains as the same objects (so their cards don't re-render)", () => {
    const before = apply(initialState, hello);
    const after = apply(before, { t: "state", sid: 1, domains: { fuel: row("fuel", {}) } });
    expect(after.domains.own_car).toBe(before.domains.own_car);
  });

  it("drops everything on a session reset and ignores state from another session", () => {
    const state = apply(initialState, hello,
      { t: "session", session: session(2) },
      { t: "state", sid: 1, domains: { own_car: row("own_car", { speed_kph: 1 }) } });
    expect(state.session?.id).toBe(2);
    expect(state.domains).toEqual({});
    expect(state.events).toEqual([]);
  });

  it("deduplicates events by id and keeps only the newest", () => {
    let state = apply(initialState, hello, { t: "event", event: event(1) }, { t: "event", event: event(2) });
    expect(state.events.map((e) => e.id)).toEqual([1, 2]);
    for (let i = 3; i < MAX_EVENTS + 10; i++) state = apply(state, { t: "event", event: event(i) });
    expect(state.events).toHaveLength(MAX_EVENTS);
    expect(state.events[state.events.length - 1].id).toBe(MAX_EVENTS + 9);
  });

  it("learns that the session ended without dropping what it holds", () => {
    const ended = { ...session(1), ended_at: 99 };
    const hb = { status: "running", game_id: "f1", updated_at: 100 };
    const state = apply(initialState, hello, { t: "session_info", session: ended });
    expect(state.session?.ended_at).toBe(99);
    expect(state.domains.own_car?.speed_kph).toBe(100); // not a reset
    // In the menus a key press makes the sampler report "running" again: still not live.
    expect(isSessionLive(state.session, hb, 101)).toBe(false);
    expect(apply(state, { t: "session_info", session: session(7) }).session?.id).toBe(1); // another session: ignored
  });

  it("counts a session as live only while the sampler runs and reports in", () => {
    const hb = { status: "running", game_id: "f1", updated_at: 100 };
    expect(isSessionLive(session(1), hb, 102)).toBe(true);
    expect(isSessionLive(session(1), hb, 106)).toBe(false); // heartbeat stale
    expect(isSessionLive(session(1), { ...hb, status: "stopped" }, 101)).toBe(false);
    expect(isSessionLive({ ...session(1), ended_at: 99 }, hb, 101)).toBe(false);
    expect(isSessionLive(null, hb, 101)).toBe(false);
  });

  it("keeps the agent's status and decisions, and drops decisions with the session", () => {
    const decision = (id: number): AgentDecision => ({
      id, session_id: 1, event_id: id, event_type: "yellow_flag", lap: 1, created_at: 5, action: "drop", reason: "duplicate",
    });
    const status = { running: true, updated_at: 100 } as AgentStatus;
    let state = apply(initialState, { ...hello, decisions: [decision(1)] } as ServerMessage,
      { t: "decision", decision: decision(2) }, { t: "decision", decision: decision(2) },
      { t: "agent_status", status });
    expect(state.decisions.map((d) => d.id)).toEqual([1, 2]);
    expect(state.agentStatus).toBe(status);
    state = apply(state, { t: "session", session: session(2) });
    expect(state.decisions).toEqual([]);
    expect(state.agentStatus).toBe(status); // the engineer outlives a session
  });

  it("counts the engineer as running only while it reports in", () => {
    const status = { running: true, updated_at: 100 } as AgentStatus;
    expect(agentHealth(status, 101)).toBe("running");
    expect(agentHealth(status, 103)).toBe("unresponsive");
    expect(agentHealth({ ...status, running: false }, 101)).toBe("stopped");
    expect(agentHealth(null, 101)).toBe("stopped");
  });

  it("tracks processes, logs and the database profile", () => {
    const state = apply(initialState,
      { t: "proc", proc: { name: "agent", state: "running", pid: 7, exit_code: null, started_at: 1, argv: [] } },
      { t: "log", proc: "agent", lines: [{ ts: 1, stream: "stderr", text: "hi" }] },
      { t: "profile", db_profile: "replay", db_path: "x" });
    expect(state.procs.agent?.state).toBe("running");
    expect(state.logs.agent.map((l) => l.text)).toEqual(["hi"]);
    expect(state.dbProfile).toBe("replay");
  });
});
