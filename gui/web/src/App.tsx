import { type ReactNode, useEffect, useState } from "react";
import { NavLink, Route, Routes, useLocation } from "react-router-dom";
import {
  ConfigIcon, DebugIcon, EngineerIcon, ExpandIcon, LiveIcon, ProcessesIcon, SessionsIcon,
} from "./components/icons";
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
import { useIsHost, useLive } from "./stores/live";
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

/** Ask the server for this browser's role, again after each reconnect (the server may have restarted). */
function useRoleFromServer(): void {
  const connected = useLive((s) => s.connected);
  useEffect(() => {
    if (!connected) return;
    api.get<Status>("/api/status").then((s) => useLive.getState().setRole(s.role)).catch(() => {});
  }, [connected]);
}

const DEBUG_KEY = "nav-debug-open";
const DEBUG_PATHS = ["/engineer", "/processes"];

function rememberedOpen(): boolean {
  try {
    return localStorage.getItem(DEBUG_KEY) === "1";
  } catch {
    return false;
  }
}

/** The engineer and process pages, for debugging: folded away unless opened (or one is showing). */
export function DebugGroup() {
  const { pathname } = useLocation();
  const here = DEBUG_PATHS.some((p) => pathname.startsWith(p));
  const [open, setOpen] = useState(() => here || rememberedOpen());
  // Going to one of its pages opens the group; it can still be folded while there.
  useEffect(() => { if (here) setOpen(true); }, [here]);
  const toggle = () => {
    setOpen(!open);
    try { localStorage.setItem(DEBUG_KEY, open ? "0" : "1"); } catch { /* remembering it is optional */ }
  };
  return (
    <>
      <button type="button" className={`nav-group${open ? " open" : ""}${here ? " here" : ""}`} aria-expanded={open}
              aria-controls="nav-debug" onClick={toggle}>
        <DebugIcon /><span>Debug</span><span className="nav-group-chevron"><ExpandIcon /></span>
      </button>
      {open ? (
        <div className="nav-sub" id="nav-debug">
          <NavLink to="/engineer"><EngineerIcon /><span>Engineer</span></NavLink>
          <NavLink to="/processes"><ProcessesIcon /><span>Processes</span></NavLink>
        </div>
      ) : null}
    </>
  );
}

/** The sidebar on wide screens; on a phone the links become a bottom tab bar. */
export function SideBar() {
  const isHost = useIsHost();
  const viewer = useLive((s) => s.role === "viewer");
  const connected = useLive((s) => s.connected);
  const profile = useLive((s) => s.dbProfile);
  return (
    <header className="sidebar">
      <span className="brand"><span className="brand-mark" aria-hidden="true" />AI Race Engineer</span>
      <nav className="nav" aria-label="Main">
        <NavLink to="/" end><LiveIcon /><span>Live</span></NavLink>
        <NavLink to="/sessions"><SessionsIcon /><span>Sessions</span></NavLink>
        {isHost ? <NavLink to="/config"><ConfigIcon /><span>Config</span></NavLink> : null}
        {isHost ? <DebugGroup /> : null}
      </nav>
      <div className="sidebar-status">
        {isHost ? <><ProcStatus name="sampler" /><ProcStatus name="agent" /></> : null}
        {viewer || profile === "replay" || !connected ? (
          <div className="sidebar-badges">
            {viewer ? <span title="This device can watch live and past sessions; controls are on the PC running the AI Race Engineer"><Badge tone="info">view only</Badge></span> : null}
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
      <p className="muted">View only: this page is only available on the PC running the AI Race Engineer.</p>
    </div>
  );
}

/** A host-only page: nothing until the role is known, then the page for the host and a notice for a viewer. */
export function HostPage({ children }: { children: ReactNode }) {
  const role = useLive((s) => s.role);
  if (role === null) return null;
  return role === "host" ? <>{children}</> : <HostOnly />;
}

export function App() {
  useEffect(() => connectLive(), []);
  useRoleFromServer();
  return (
    <div className="shell">
      <SideBar />
      <main>
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/processes" element={<HostPage><Processes /></HostPage>} />
          <Route path="/engineer" element={<HostPage><Engineer /></HostPage>} />
          <Route path="/sessions" element={<Sessions />} />
          <Route path="/sessions/:sid" element={<SessionDetail />} />
          <Route path="/sessions/:sid/playback" element={<Playback />} />
          <Route path="/config" element={<HostPage><Config /></HostPage>} />
          <Route path="*" element={<Dashboard />} />
        </Routes>
      </main>
    </div>
  );
}
