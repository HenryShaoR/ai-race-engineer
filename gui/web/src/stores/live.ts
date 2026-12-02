// Live state: what the /ws stream says, reduced into one zustand store.
// `reduce` is pure (tested on its own). Components read narrow slices with `useLive(selector)`
// so a 20 Hz own_car update only re-renders what shows own_car; charts subscribe outside React.

import { create } from "zustand";
import type {
  AgentDecision, AgentStatus, ConversationTurn, DomainName, DomainRow, Domains, Heartbeat, LogLine, ProcInfo, ProcName, RaceEvent,
  Role, ServerMessage, SessionRow,
} from "../lib/types";

export const MAX_EVENTS = 100;
export const MAX_TURNS = 50;
export const MAX_LOG_LINES = 2000;
export const MAX_DECISIONS = 300;

export interface LiveState {
  connected: boolean;
  /** This browser's role, from /api/status; null until it answers. */
  role: Role | null;
  dbProfile: string;
  session: SessionRow | null;
  heartbeat: Heartbeat | null;
  domains: Domains;
  /** Server timestamp of each domain's latest value. */
  updatedAt: Partial<Record<DomainName, number>>;
  events: RaceEvent[];
  turns: ConversationTurn[];
  procs: Partial<Record<ProcName, ProcInfo>>;
  logs: Record<ProcName, LogLine[]>;
  agentStatus: AgentStatus | null;
  decisions: AgentDecision[];
}

export const initialState: LiveState = {
  connected: false,
  role: null,
  dbProfile: "live",
  session: null,
  heartbeat: null,
  domains: {},
  updatedAt: {},
  events: [],
  turns: [],
  procs: {},
  logs: { sampler: [], agent: [] },
  agentStatus: null,
  decisions: [],
};

function applyRows(state: LiveState, rows: Partial<Record<DomainName, DomainRow>>, fresh: boolean): Partial<LiveState> {
  const domains: Domains = fresh ? {} : { ...state.domains };
  const updatedAt = fresh ? {} : { ...state.updatedAt };
  for (const [name, row] of Object.entries(rows) as [DomainName, DomainRow][]) {
    (domains as Record<string, unknown>)[name] = row.payload;
    updatedAt[name] = row.updated_at;
  }
  return { domains, updatedAt };
}

/** Append items not already present (by id), keeping the newest `max`. */
function appendById<T extends { id: number }>(list: T[], items: T[], max: number): T[] {
  const seen = new Set(list.map((item) => item.id));
  const merged = [...list, ...items.filter((item) => !seen.has(item.id))];
  merged.sort((a, b) => a.id - b.id);
  return merged.length > max ? merged.slice(merged.length - max) : merged;
}

function procsById(list: ProcInfo[]): Partial<Record<ProcName, ProcInfo>> {
  return Object.fromEntries(list.map((p) => [p.name, p]));
}

export function reduce(state: LiveState, msg: ServerMessage): Partial<LiveState> {
  switch (msg.t) {
    case "hello":
      return {
        dbProfile: msg.db_profile,
        session: msg.session,
        heartbeat: msg.heartbeat,
        procs: procsById(msg.processes),
        events: appendById([], msg.events, MAX_EVENTS),
        turns: appendById([], msg.turns, MAX_TURNS),
        agentStatus: msg.agent_status ?? null,
        decisions: appendById([], msg.decisions ?? [], MAX_DECISIONS),
        ...applyRows(state, msg.domains, true),
      };
    case "session":
      // A new session, or the sampler restarted: everything held so far belongs to the old one.
      return { session: msg.session, domains: {}, updatedAt: {}, events: [], turns: [], decisions: [] };
    case "session_info":
      // The same session's row changed (e.g. it ended): update it, keep everything else.
      return msg.session && state.session?.id === msg.session.id ? { session: msg.session } : {};
    case "profile":
      return { dbProfile: msg.db_profile };
    case "state":
      if (state.session && msg.sid !== state.session.id) return {};
      return applyRows(state, msg.domains, false);
    case "heartbeat": {
      const { t: _t, ...heartbeat } = msg;
      void _t;
      return { heartbeat };
    }
    case "event":
      return { events: appendById(state.events, [msg.event], MAX_EVENTS) };
    case "turn":
      return { turns: appendById(state.turns, [msg.turn], MAX_TURNS) };
    case "proc":
      return { procs: { ...state.procs, [msg.proc.name]: msg.proc } };
    case "agent_status":
      return { agentStatus: msg.status };
    case "decision":
      return { decisions: appendById(state.decisions, [msg.decision], MAX_DECISIONS) };
    case "log": {
      const lines = [...state.logs[msg.proc], ...msg.lines];
      const trimmed = lines.length > MAX_LOG_LINES ? lines.slice(lines.length - MAX_LOG_LINES) : lines;
      return { logs: { ...state.logs, [msg.proc]: trimmed } };
    }
    default:
      return {};
  }
}

/** Seconds without a heartbeat after which a "running" sampler counts as gone. */
export const HEARTBEAT_STALE_S = 5;

/** Whether a session is being driven now: not ended, and the sampler is running and recently heard from. */
export function isSessionLive(session: SessionRow | null, heartbeat: Heartbeat | null, nowS: number): boolean {
  if (!session || session.ended_at !== null || !heartbeat) return false;
  return heartbeat.status === "running" && nowS - heartbeat.updated_at < HEARTBEAT_STALE_S;
}

/** Seconds without a status after which a "running" engineer counts as not responding (it sends 4 a second). */
export const AGENT_STALE_S = 2;

export type AgentHealth = "running" | "unresponsive" | "stopped";

export function agentHealth(status: AgentStatus | null, nowS: number): AgentHealth {
  if (!status?.running) return "stopped";
  return nowS - status.updated_at > AGENT_STALE_S ? "unresponsive" : "running";
}

interface LiveActions {
  dispatch: (msg: ServerMessage) => void;
  setConnected: (connected: boolean) => void;
  setRole: (role: Role) => void;
  setLogs: (proc: ProcName, lines: LogLine[]) => void;
}

export const useLive = create<LiveState & LiveActions>()((set) => ({
  ...initialState,
  dispatch: (msg) => set((state) => reduce(state, msg)),
  setConnected: (connected) => set({ connected }),
  setRole: (role) => set({ role }),
  setLogs: (proc, lines) => set((state) => ({ logs: { ...state.logs, [proc]: lines.slice(-MAX_LOG_LINES) } })),
}));

/** Whether this browser is on the host PC (full access); false while unknown, so controls never flash for viewers. */
export function useIsHost(): boolean {
  return useLive((s) => s.role === "host");
}
