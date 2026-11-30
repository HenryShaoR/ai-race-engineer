import { useEffect, useState } from "react";
import { NavLink, Route, Routes } from "react-router-dom";
import { ConfigIcon, EngineerIcon, LiveIcon, ProcessesIcon, SessionsIcon } from "./components/icons";
import { Badge } from "./components/ui";
import { api } from "./lib/api";
import type { Status } from "./lib/types";
import { connectLive } from "./lib/ws";
import { Config } from "./pages/Config";
import { Dashboard } from "./pages/Dashboard";
import { Engineer } from "./pages/Engineer";
import { Playback } from "./pages/Playback";
import { Processes } from "./pages/Processes";
import { SessionDetail } from "./pages/SessionDetail";
import { Sessions } from "./pages/Sessions";
import { useLive } from "./stores/live";
import "./stores/telemetry";

const PROC_TITLE = { sampler: "Sampler", agent: "Engineer" } as const;

function ProcStatus({ name }: { name: "sampler" | "agent" }) {
  const state = useLive((s) => s.procs[name]?.state ?? "stopped");
  const tone = state === "running" ? "good" : state === "crashed" ? "bad" : state === "stopping" ? "warn" : "idle";
  return (
    <NavLink to="/processes" className="proc-status" title={`${PROC_TITLE[name]}: ${state}`}>
      <span className={`dot ${tone}${state === "running" ? " pulse" : ""}`} />
      <span className="proc-status-name">{PROC_TITLE[name]}</span>
      <span className="proc-status-state">{state}</span>
    </NavLink>
  );
}

/** Whether this browser runs on the GUI's own PC; config is only offered there. */
function useIsHost(): boolean | null {
  const [local, setLocal] = useState<boolean | null>(null);
  useEffect(() => {
    api.get<Status>("/api/status").then((s) => setLocal(s.client_local)).catch(() => setLocal(false));
  }, []);
  return local;
}

/** The sidebar on wide screens; on a phone the links become a bottom tab bar. */
function SideBar({ isHost }: { isHost: boolean }) {
  const connected = useLive((s) => s.connected);
  const profile = useLive((s) => s.dbProfile);
  return (
    <header className="sidebar">
      <span className="brand"><span className="brand-mark" aria-hidden="true" />AI Race Engineer</span>
      <nav className="nav" aria-label="Main">
        <NavLink to="/" end><LiveIcon /><span>Live</span></NavLink>
        <NavLink to="/engineer"><EngineerIcon /><span>Engineer</span></NavLink>
        <NavLink to="/sessions"><SessionsIcon /><span>Sessions</span></NavLink>
        <NavLink to="/processes"><ProcessesIcon /><span>Processes</span></NavLink>
        {isHost ? <NavLink to="/config"><ConfigIcon /><span>Config</span></NavLink> : null}
      </nav>
      <div className="sidebar-status">
        <ProcStatus name="sampler" />
        <ProcStatus name="agent" />
        {profile === "replay" || !connected ? (
          <div className="sidebar-badges">
            {profile === "replay" ? <span title="Showing the replay database"><Badge tone="info">replay database</Badge></span> : null}
            {connected ? null : <span title="Lost the connection to racing-gui"><Badge tone="bad">disconnected</Badge></span>}
          </div>
        ) : null}
      </div>
    </header>
  );
}

function HostOnly() {
  return (
    <div className="page">
      <p className="muted">Configuration can only be changed on the PC running the AI Race Engineer.</p>
    </div>
  );
}

export function App() {
  useEffect(() => connectLive(), []);
  const isHost = useIsHost();
  return (
    <div className="shell">
      <SideBar isHost={isHost === true} />
      <main>
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/processes" element={<Processes />} />
          <Route path="/engineer" element={<Engineer />} />
          <Route path="/sessions" element={<Sessions />} />
          <Route path="/sessions/:sid" element={<SessionDetail isHost={isHost === true} />} />
          <Route path="/sessions/:sid/playback" element={<Playback />} />
          <Route path="/config" element={isHost === null ? null : isHost ? <Config /> : <HostOnly />} />
          <Route path="*" element={<Dashboard />} />
        </Routes>
      </main>
    </div>
  );
}
