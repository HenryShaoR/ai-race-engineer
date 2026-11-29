import { useEffect } from "react";
import { NavLink, Route, Routes } from "react-router-dom";
import { Badge } from "./components/ui";
import { connectLive } from "./lib/ws";
import { Config } from "./pages/Config";
import { Dashboard } from "./pages/Dashboard";
import { Processes } from "./pages/Processes";
import { Sessions } from "./pages/Sessions";
import { useLive } from "./stores/live";
import "./stores/telemetry";

function ProcDot({ name }: { name: "sampler" | "agent" }) {
  const state = useLive((s) => s.procs[name]?.state ?? "stopped");
  const tone = state === "running" ? "good" : state === "crashed" ? "bad" : state === "stopping" ? "warn" : "idle";
  return <span className={`dot ${tone}`} title={`${name}: ${state}`} />;
}

function TopBar() {
  const connected = useLive((s) => s.connected);
  const profile = useLive((s) => s.dbProfile);
  return (
    <header className="topbar">
      <span className="brand">AI Race Engineer</span>
      <nav>
        <NavLink to="/" end>Live</NavLink>
        <NavLink to="/processes"><ProcDot name="sampler" /><ProcDot name="agent" /> Processes</NavLink>
        <NavLink to="/sessions">Sessions</NavLink>
        <NavLink to="/config">Config</NavLink>
      </nav>
      <span className="topbar-right">
        {profile === "replay" ? <Badge tone="info">replay database</Badge> : null}
        {connected ? null : <Badge tone="bad">disconnected</Badge>}
      </span>
    </header>
  );
}

export function App() {
  useEffect(() => connectLive(), []);
  return (
    <>
      <TopBar />
      <main>
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/processes" element={<Processes />} />
          <Route path="/sessions" element={<Sessions />} />
          <Route path="/config" element={<Config />} />
          <Route path="*" element={<Dashboard />} />
        </Routes>
      </main>
    </>
  );
}
