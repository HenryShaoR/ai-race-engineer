import { useEffect, useState } from "react";
import { NavLink, Route, Routes } from "react-router-dom";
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

function ProcDot({ name }: { name: "sampler" | "agent" }) {
  const state = useLive((s) => s.procs[name]?.state ?? "stopped");
  const tone = state === "running" ? "good" : state === "crashed" ? "bad" : state === "stopping" ? "warn" : "idle";
  return <span className={`dot ${tone}`} title={`${name}: ${state}`} />;
}

/** Whether this browser runs on the GUI's own PC; config is only offered there. */
function useIsHost(): boolean | null {
  const [local, setLocal] = useState<boolean | null>(null);
  useEffect(() => {
    api.get<Status>("/api/status").then((s) => setLocal(s.client_local)).catch(() => setLocal(false));
  }, []);
  return local;
}

function TopBar({ isHost }: { isHost: boolean }) {
  const connected = useLive((s) => s.connected);
  const profile = useLive((s) => s.dbProfile);
  return (
    <header className="topbar">
      <span className="brand">AI Race Engineer</span>
      <nav>
        <NavLink to="/" end>Live</NavLink>
        <NavLink to="/processes"><ProcDot name="sampler" /><ProcDot name="agent" /> Processes</NavLink>
        <NavLink to="/engineer">Engineer</NavLink>
        <NavLink to="/sessions">Sessions</NavLink>
        {isHost ? <NavLink to="/config">Config</NavLink> : null}
      </nav>
      <span className="topbar-right">
        {profile === "replay" ? <Badge tone="info">replay database</Badge> : null}
        {connected ? null : <Badge tone="bad">disconnected</Badge>}
      </span>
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
    <>
      <TopBar isHost={isHost === true} />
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
    </>
  );
}
