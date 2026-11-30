// Start, stop and watch the sampler and the agent.

import { useEffect, useMemo, useRef, useState } from "react";
import { Badge, Card, Empty, PageHeader } from "../components/ui";
import { api } from "../lib/api";
import { bytes, clock, dateTime } from "../lib/format";
import type { LogLine, ProcInfo, ProcName, ProcStateName, Recording } from "../lib/types";
import { useLive } from "../stores/live";

const STATE_TONE: Record<ProcStateName, "good" | "warn" | "bad" | "idle"> = {
  running: "good", stopping: "warn", stopped: "idle", exited: "idle", crashed: "bad",
};

function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, run };
}

function ProcHeader({ proc }: { proc: ProcInfo | undefined }) {
  const state = proc?.state ?? "stopped";
  return (
    <span className="proc-head">
      <Badge tone={STATE_TONE[state]}>{state}</Badge>
      {proc?.pid && proc.state === "running" ? <span className="muted">pid {proc.pid}</span> : null}
      {proc?.exit_code !== null && proc?.exit_code !== undefined && proc.state !== "running"
        ? <span className="muted">exit {proc.exit_code}</span> : null}
    </span>
  );
}

function Controls({ name, proc, start, children }: {
  name: ProcName; proc: ProcInfo | undefined; start: () => Promise<unknown>; children?: React.ReactNode;
}) {
  const { busy, error, run } = useAction();
  const running = proc?.state === "running" || proc?.state === "stopping";
  return (
    <div className="controls">
      {children}
      <div className="buttons">
        <button className="primary" disabled={busy || running} onClick={() => run(start)}>Start</button>
        <button disabled={busy || !running} onClick={() => run(() => api.post(`/api/processes/${name}/stop`))}>Stop</button>
        <button disabled={busy || !proc?.argv.length} onClick={() => run(() => api.post(`/api/processes/${name}/restart`))}>Restart</button>
      </div>
      {error ? <p className="bad-text">{error}</p> : null}
      {proc?.argv.length ? <code className="argv">{proc.argv.slice(1).join(" ")}</code> : null}
      {proc?.started_at ? <span className="muted">started {dateTime(proc.started_at)}</span> : null}
    </div>
  );
}

function SamplerCard() {
  const proc = useLive((s) => s.procs.sampler);
  const [mode, setMode] = useState<"live" | "replay">("live");
  const [recordings, setRecordings] = useState<Recording[]>([]);
  const [recording, setRecording] = useState("");
  const [speed, setSpeed] = useState(1);

  useEffect(() => {
    api.get<{ items: Recording[] }>("/api/recordings").then((r) => {
      setRecordings(r.items);
      setRecording((current) => current || r.items[0]?.path || "");
    }).catch(() => setRecordings([]));
  }, []);

  const start = () => api.post("/api/processes/sampler/start",
    mode === "live" ? { mode } : { mode, replay_path: recording, speed });

  return (
    <Card title="Sampler" className={`proc-card ${proc?.state ?? "stopped"}`} extra={<ProcHeader proc={proc} />}>
      <p className="muted">Reads the game's telemetry and writes it to the database.</p>
      <Controls name="sampler" proc={proc} start={start}>
        <div className="choice">
          <label><input type="radio" checked={mode === "live"} onChange={() => setMode("live")} /> Live game</label>
          <label><input type="radio" checked={mode === "replay"} onChange={() => setMode("replay")} /> Replay a recording</label>
        </div>
        {mode === "replay" ? (
          <div className="field-row">
            <select value={recording} onChange={(e) => setRecording(e.target.value)} disabled={!recordings.length}>
              {recordings.length === 0 ? <option>No .rec files found</option> : null}
              {recordings.map((r) => <option key={r.path} value={r.path}>{r.name} ({bytes(r.size)})</option>)}
            </select>
            <label>Speed
              <select value={speed} onChange={(e) => setSpeed(Number(e.target.value))}>
                {[1, 2, 4, 8, 0].map((s) => <option key={s} value={s}>{s === 0 ? "as fast as possible" : `${s}×`}</option>)}
              </select>
            </label>
          </div>
        ) : null}
        {mode === "replay" ? <p className="muted small">Replays go to the replay database, not your race history.</p> : null}
      </Controls>
    </Card>
  );
}

function AgentCard() {
  const proc = useLive((s) => s.procs.agent);
  const [fake, setFake] = useState(false);
  return (
    <Card title="Engineer" className={`proc-card ${proc?.state ?? "stopped"}`} extra={<ProcHeader proc={proc} />}>
      <p className="muted">The voice race engineer: reads the database, talks to you.</p>
      <Controls name="agent" proc={proc} start={() => api.post("/api/processes/agent/start", { fake })}>
        <div className="choice">
          <label><input type="checkbox" checked={fake} onChange={(e) => setFake(e.target.checked)} /> Offline test voice (no API calls)</label>
        </div>
      </Controls>
    </Card>
  );
}

function LogView({ name }: { name: ProcName }) {
  const lines = useLive((s) => s.logs[name]);
  const setLogs = useLive((s) => s.setLogs);
  const [filter, setFilter] = useState("");
  const [follow, setFollow] = useState(true);
  const box = useRef<HTMLPreElement>(null);

  useEffect(() => {
    api.get<{ lines: LogLine[] }>(`/api/processes/${name}/logs?tail=2000`).then((r) => setLogs(name, r.lines)).catch(() => {});
  }, [name, setLogs]);

  const shown = useMemo(() => {
    const needle = filter.trim().toLowerCase();
    return needle ? lines.filter((l) => l.text.toLowerCase().includes(needle)) : lines;
  }, [lines, filter]);

  useEffect(() => {
    if (follow && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [shown, follow]);

  return (
    <Card title={`${name === "agent" ? "Engineer" : "Sampler"} log`} className="span-2"
          extra={(
            <span className="field-row">
              <input type="search" placeholder="Filter" aria-label="Filter the log" value={filter} onChange={(e) => setFilter(e.target.value)} />
              <label><input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> Follow</label>
            </span>
          )}>
      {shown.length === 0 ? <Empty>No output yet.</Empty> : (
        <pre className="log" ref={box}>
          {shown.map((l, i) => (
            <div key={i} className={`log-${l.stream}${/\b(ERROR|CRITICAL|Traceback)\b/.test(l.text) ? " log-error" : /\bWARNING\b/.test(l.text) ? " log-warn" : ""}`}>
              <span className="muted">{clock(l.ts)} </span>{l.text}
            </div>
          ))}
        </pre>
      )}
    </Card>
  );
}

export function Processes() {
  return (
    <div className="page">
      <PageHeader title="Processes" subtitle="Start and stop the sampler and the engineer, and watch what they log." />
      <div className="grid two">
        <SamplerCard />
        <AgentCard />
        <LogView name="sampler" />
        <LogView name="agent" />
      </div>
    </div>
  );
}
