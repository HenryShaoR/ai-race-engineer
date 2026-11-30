// The engineer view: what the running engineer is doing, what it decided about each event, and
// tools to talk to it (typed messages, test callouts, stopping its speech).

import { type FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { TurnView } from "../components/SessionRadio";
import { ToolRunner } from "../components/ToolRunner";
import { Badge, Card, Empty, PageHeader, Stat } from "../components/ui";
import { api, ApiError } from "../lib/api";
import { clock, DASH, label, num } from "../lib/format";
import type { AgentCommand, AgentDecision, AgentStatus } from "../lib/types";
import { useNow } from "../lib/useNow";
import { type AgentHealth, agentHealth, useLive } from "../stores/live";

const HEALTH: Record<AgentHealth, { tone: "good" | "bad" | "idle"; text: string }> = {
  running: { tone: "good", text: "running" },
  unresponsive: { tone: "bad", text: "not responding" },
  stopped: { tone: "idle", text: "stopped" },
};

const ACTION_TEXT: Record<AgentDecision["action"], string> = {
  speak_fixed: "callout", inject_and_respond: "spoke", inject_silent: "noted silently", drop: "dropped",
};
const ACTION_TONE: Record<AgentDecision["action"], "good" | "info" | "idle"> = {
  speak_fixed: "good", inject_and_respond: "good", inject_silent: "info", drop: "idle",
};

type ActionFilter = "all" | "spoken" | "silent" | "dropped";
const FILTERS: Record<ActionFilter, (d: AgentDecision) => boolean> = {
  all: () => true,
  spoken: (d) => d.action === "speak_fixed" || d.action === "inject_and_respond",
  silent: (d) => d.action === "inject_silent",
  dropped: (d) => d.action === "drop",
};

const POLL_MS = 500;
const POLL_FOR_MS = 60_000;

/** Queue a command for the engineer and follow it until it finishes. */
function useCommand() {
  const [state, setState] = useState<{ busy: boolean; message: string | null; bad: boolean }>(
    { busy: false, message: null, bad: false });
  const alive = useRef(true);
  useEffect(() => () => { alive.current = false; }, []);

  const send = async (kind: string, payload: Record<string, unknown> = {}): Promise<boolean> => {
    setState({ busy: true, message: null, bad: false });
    try {
      const { id } = await api.post<{ id: number }>("/api/agent/commands", { kind, payload });
      const until = Date.now() + POLL_FOR_MS;
      while (alive.current && Date.now() < until) {
        await new Promise((r) => setTimeout(r, POLL_MS));
        const cmd = await api.get<AgentCommand>(`/api/agent/commands/${id}`);
        if (cmd.status === "pending" || cmd.status === "running") continue;
        const ok = cmd.status === "done";
        const message = ok ? null : cmd.status === "expired" ? "The engineer did not pick it up in time" : cmd.result?.error ?? "Failed";
        if (alive.current) setState({ busy: false, message, bad: !ok });
        return ok;
      }
      if (alive.current) setState({ busy: false, message: "Still waiting for the engineer", bad: true });
    } catch (err) {
      if (alive.current) setState({ busy: false, message: err instanceof ApiError ? err.message : String(err), bad: true });
    }
    return false;
  };
  return { ...state, send };
}

function StatusCard({ status, health }: { status: AgentStatus | null; health: AgentHealth }) {
  const h = HEALTH[health];
  const speaking = status?.speaking;
  return (
    <Card title="Engineer" extra={<Badge tone={h.tone}>{h.text}</Badge>}>
      {status === null ? <Empty>The engineer has not run against this database yet.</Empty> : (
        <div className="stats">
          <Stat label="Voice" value={label(status.backend.replace(/Backend$/, ""))} />
          <Stat label="Model" value={status.model ?? status.provider ?? DASH} />
          <Stat label="Game" value={status.game_id ?? DASH} />
          <Stat label="Speaking" value={health !== "running" ? DASH : speaking
            ? `${label(speaking.kind)}${speaking.event_type ? ` · ${label(speaking.event_type)}` : ""}` : "no"} />
          <Stat label="Queued" value={health === "running" ? status.queued : DASH} />
          <Stat label="Turns" value={status.turns} />
        </div>
      )}
    </Card>
  );
}

const METER_FLOOR_DB = -80;
const pct = (dbfs: number) => `${Math.max(0, Math.min(100, ((dbfs - METER_FLOOR_DB) / -METER_FLOOR_DB) * 100))}%`;

export function MicMeter({ ptt }: { ptt: NonNullable<AgentStatus["ptt"]> }) {
  const level = ptt.level_dbfs ?? METER_FLOOR_DB;
  return (
    <div>
      <div className="meter" role="meter" aria-valuemin={METER_FLOOR_DB} aria-valuemax={0} aria-valuenow={level}
           aria-label="Microphone level">
        <div className={`meter-fill${ptt.recording ? " live" : ""}`} style={{ width: pct(level) }} />
        <div className="meter-mark" style={{ left: pct(ptt.min_rms_dbfs) }} title={`Quietest speech that counts (${ptt.min_rms_dbfs} dBFS)`} />
        <div className="meter-mark gate" style={{ left: pct(ptt.max_gate_dbfs) }} title={`Speech threshold cap (${ptt.max_gate_dbfs} dBFS)`} />
        {ptt.ambient_dbfs !== null
          ? <div className="meter-mark ambient" style={{ left: pct(ptt.ambient_dbfs) }} title={`Background noise (${num(ptt.ambient_dbfs, 1)} dBFS)`} />
          : null}
      </div>
      <p className="muted meter-caption">
        {num(ptt.level_dbfs, 1, " dBFS")} · background {num(ptt.ambient_dbfs, 1, " dBFS")} · the marks are the speech
        threshold ({ptt.min_rms_dbfs} to {ptt.max_gate_dbfs} dBFS)
      </p>
    </div>
  );
}

type Ptt = NonNullable<AgentStatus["ptt"]>;
type MeterReading = Pick<Ptt, "level_dbfs" | "ambient_dbfs" | "min_rms_dbfs" | "max_gate_dbfs">;
const METER_POLL_MS = 200;

/** The microphone level from racing-ptt meter, read while the engineer is stopped (it has the mic otherwise). */
function useStandaloneMeter(enabled: boolean): { reading: MeterReading | null; error: string | null } {
  const [state, setState] = useState<{ reading: MeterReading | null; error: string | null }>({ reading: null, error: null });
  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const r = await api.get<{ reading: MeterReading | null; error: string | null }>("/api/voice/meter");
        if (alive) setState(r);
      } catch (err) {
        if (alive) setState({ reading: null, error: err instanceof ApiError ? err.message : String(err) });
      }
      if (alive) timer = setTimeout(poll, METER_POLL_MS);
    };
    void poll();
    return () => { alive = false; clearTimeout(timer); };
  }, [enabled]);
  return enabled ? state : { reading: null, error: null };
}

function MicCard({ status, health }: { status: AgentStatus | null; health: AgentHealth }) {
  const ptt = status?.ptt;
  const live = health === "running";
  // Not while the engineer runs, nor before its status has arrived (it holds the microphone then).
  const agentProc = useLive((s) => s.procs.agent?.state);
  const standalone = useStandaloneMeter(!live && agentProc !== undefined && agentProc !== "running");
  const badge = ptt && live
    ? <Badge tone={ptt.recording ? "good" : "idle"}>{ptt.source === "none" ? "always on" : ptt.recording ? "listening" : "push to talk"}</Badge>
    : <Badge tone="idle">test</Badge>;
  let body;
  if (live) {
    body = ptt ? <MicMeter ptt={ptt} /> : <Empty>The engineer runs without a microphone.</Empty>;
  } else if (standalone.error) {
    body = <p className="error">{standalone.error}</p>;
  } else if (standalone.reading) {
    body = <MicMeter ptt={{ source: null, held: false, recording: false, ...standalone.reading }} />;
  } else {
    body = <Empty>Opening the microphone…</Empty>;
  }
  return <Card title="Microphone" extra={badge}>{body}</Card>;
}

function PolicyCard({ status }: { status: AgentStatus | null }) {
  const p = status?.policy;
  return (
    <Card title="Event filter">
      {!p ? <Empty>No events yet.</Empty> : (
        <div className="stats">
          <Stat label="Events" value={p.decisions} />
          <Stat label="Expired" value={p.dropped_expired} />
          <Stat label="Duplicates" value={p.dropped_duplicate} />
          <Stat label="Throttled" value={p.dropped_throttled} />
        </div>
      )}
    </Card>
  );
}

function ChatCard({ live }: { live: boolean }) {
  const turns = useLive((s) => s.turns);
  const recent = turns.slice(-8);
  const [text, setText] = useState("");
  const chat = useCommand();
  const stop = useCommand();
  const log = useRef<HTMLDivElement>(null);
  const newest = recent[recent.length - 1]?.id;
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight; // keep the newest turn in view
  }, [newest]);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    const message = text.trim();
    if (!message) return;
    setText("");
    if (!(await chat.send("text_message", { text: message }))) setText(message);
  };

  return (
    <Card title="Talk to the engineer"
          extra={<button type="button" disabled={!live || stop.busy} onClick={() => void stop.send("cancel_speech")}>Stop speaking</button>}>
      {recent.length ? <div className="chat-log" ref={log}>{recent.map((t) => <TurnView key={t.id} turn={t} />)}</div>
        : <Empty>Nothing said this session yet.</Empty>}
      <form className="chat-input" onSubmit={submit}>
        <input type="text" value={text} maxLength={500} disabled={!live} aria-label="Message to the engineer"
               placeholder={live ? "Type a message; the engineer answers on the radio" : "Start the engineer to send a message"}
               onChange={(e) => setText(e.target.value)} />
        <button type="submit" disabled={!live || chat.busy || !text.trim()}>{chat.busy ? "Waiting…" : "Send"}</button>
      </form>
      {chat.message ? <p className="error">{chat.message}</p> : null}
      {stop.message ? <p className="error">{stop.message}</p> : null}
    </Card>
  );
}

interface CalloutInfo { clip: string; event_type: string; phrase: string | null; recorded: boolean }

/** The callouts racing-ptt can play while the engineer is stopped (it plays them itself otherwise). */
function useStoppedCallouts(enabled: boolean): CalloutInfo[] {
  const [items, setItems] = useState<CalloutInfo[]>([]);
  useEffect(() => {
    if (!enabled) return;
    api.get<{ items?: CalloutInfo[] }>("/api/voice/callouts").then((r) => setItems(r.items ?? [])).catch(() => setItems([]));
  }, [enabled]);
  return items;
}

function SayBox({ live }: { live: boolean }) {
  const [text, setText] = useState("");
  const say = useCommand();
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (text.trim() && (await say.send("say", { text: text.trim() }))) setText("");
  };
  return (
    <form className="chat-input" onSubmit={submit}>
      <input type="text" value={text} maxLength={500} disabled={!live} aria-label="Words to say"
             placeholder={live ? "Say this in the engineer's voice" : "Start the engineer to test its voice"}
             onChange={(e) => setText(e.target.value)} />
      <button type="submit" disabled={!live || say.busy || !text.trim()}>{say.busy ? "Saying…" : "Say it"}</button>
      {say.message ? <p className="error">{say.message}</p> : null}
    </form>
  );
}

function CalloutCard({ status, live, agentKnown }: { status: AgentStatus | null; live: boolean; agentKnown: boolean }) {
  const cmd = useCommand();
  const [last, setLast] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [playing, setPlaying] = useState(false);
  const stopped = useStoppedCallouts(agentKnown && !live);
  const clips = live ? status?.callout_clips ?? [] : stopped.map((c) => c.clip);
  const phrase = (t: string) => stopped.find((c) => c.clip === t);

  const play = async (t: string) => {
    setLast(t);
    setError(null);
    if (live) return void cmd.send("test_callout", { clip: t });
    setPlaying(true);
    try {
      await api.post("/api/voice/play-callout", { clip: t });
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setPlaying(false);
    }
  };

  return (
    <Card title="Voice tests" extra={<span className="muted small">{live ? "through the engineer" : "on this PC's speakers"}</span>}>
      {!clips.length ? <Empty>No callouts to test.</Empty> : (
        <div className="callout-grid">
          {clips.map((t) => (
            <button key={t} type="button" disabled={cmd.busy || playing}
                    title={phrase(t) ? `${phrase(t)?.phrase ?? ""}${phrase(t)?.recorded ? "" : " (no WAV recorded: a tone plays)"}` : undefined}
                    onClick={() => void play(t)}>
              {label(t)}
            </button>
          ))}
        </div>
      )}
      {cmd.message || error ? <p className="error">{last ? `${label(last)}: ` : ""}{cmd.message ?? error}</p> : null}
      <SayBox live={live} />
    </Card>
  );
}

function DecisionsCard({ decisions }: { decisions: AgentDecision[] }) {
  const [filter, setFilter] = useState<ActionFilter>("all");
  const [type, setType] = useState("");
  const shown = useMemo(() => decisions
    .filter(FILTERS[filter])
    .filter((d) => !type || d.event_type === type)
    .slice().reverse(), [decisions, filter, type]);
  const types = useMemo(() => [...new Set(decisions.map((d) => d.event_type))].sort(), [decisions]);
  const turns = useLive((s) => s.turns);
  // What the engineer said about each event (its callout or proactive turn), by event id.
  const said = useMemo(() => new Map(turns.filter((t) => t.event_id != null).map((t) => [t.event_id, t.text_out])), [turns]);
  return (
    <Card title="Event decisions" className="decisions" extra={
      <span className="filters">
        <select value={filter} onChange={(e) => setFilter(e.target.value as ActionFilter)} aria-label="Action">
          {Object.keys(FILTERS).map((f) => <option key={f} value={f}>{label(f)}</option>)}
        </select>
        <select value={type} onChange={(e) => setType(e.target.value)} aria-label="Event type">
          <option value="">All events</option>
          {types.map((t) => <option key={t} value={t}>{label(t)}</option>)}
        </select>
      </span>
    }>
      {!shown.length ? <Empty>No events this session{filter !== "all" || type ? " match the filter" : ""}.</Empty> : (
        <div className="table-wrap"><table className="table compact">
          <thead><tr><th>Time</th><th>Lap</th><th>Event</th><th>Action</th><th>Why</th><th>Said</th></tr></thead>
          <tbody>
            {shown.map((d) => (
              <tr key={d.id} className={`decision ${d.action}`}>
                <td>{clock(d.created_at)}</td>
                <td>{d.lap ?? DASH}</td>
                <td>{label(d.event_type)}</td>
                <td><Badge tone={ACTION_TONE[d.action] ?? "idle"}>{ACTION_TEXT[d.action] ?? d.action}</Badge></td>
                <td>{label(d.reason)}</td>
                <td className="wrap">{d.event_id != null ? said.get(d.event_id) ?? "" : ""}</td>
              </tr>
            ))}
          </tbody>
        </table></div>
      )}
    </Card>
  );
}

export function Engineer() {
  const status = useLive((s) => s.agentStatus);
  const decisions = useLive((s) => s.decisions);
  const now = useNow(1000);
  const health = agentHealth(status, now);
  const live = health === "running";
  const agentProc = useLive((s) => s.procs.agent?.state);
  return (
    <div className="page">
      <PageHeader title="Engineer" subtitle="What the engineer is doing, what it decided about each event, and ways to talk to it." />
      <div className="grid three">
        <StatusCard status={status} health={health} />
        <MicCard status={status} health={health} />
        <PolicyCard status={status} />
      </div>
      <div className="grid two">
        <ChatCard live={live} />
        <CalloutCard status={status} live={live} agentKnown={agentProc !== undefined} />
      </div>
      <DecisionsCard decisions={decisions} />
      <ToolRunner />
    </div>
  );
}
