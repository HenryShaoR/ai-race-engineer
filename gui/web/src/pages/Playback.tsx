// Play a past session back on the live dashboard: its stored samples drive the same cards, with a
// progress bar to seek and a speed control.

import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { create } from "zustand";
import { BackIcon, PauseIcon, PlayIcon } from "../components/icons";
import { Badge } from "../components/ui";
import { api, useApi } from "../lib/api";
import { DashContext, type DashSource, type StoreHook } from "../lib/dash";
import { label } from "../lib/format";
import { useGameNames } from "../lib/games";
import { elapsed, type Frame, frameIndexAt, stateAt } from "../lib/playback";
import { Ring } from "../lib/ring";
import type { ConversationTurn, RaceEvent, SessionDetail, TimelineItem } from "../lib/types";
import { initialState, type LiveState } from "../stores/live";
import { HISTORY_S } from "../stores/telemetry";
import { Dashboard } from "./Dashboard";

const PAGE = 2000;
const TICK_MS = 100;
export const SPEEDS = [0.5, 1, 2, 4, 8, 16];

interface FramesPage { frames: Frame[]; first: number | null; last: number | null; count: number }

/** Every frame of the session, loaded page by page (playback can start with the first page). */
function useFrames(sid: string | undefined) {
  const [state, setState] = useState<{ frames: Frame[]; first: number | null; last: number | null; done: boolean }>(
    { frames: [], first: null, last: null, done: false });
  useEffect(() => {
    if (!sid) return;
    let alive = true;
    (async () => {
      const frames: Frame[] = [];
      let from = 0;
      for (;;) {
        const page = await api.get<FramesPage>(`/api/sessions/${sid}/frames?from=${from}&limit=${PAGE}`);
        if (!alive) return;
        frames.push(...page.frames);
        const done = page.frames.length < PAGE;
        setState({ frames: [...frames], first: page.first, last: page.last, done });
        if (done) return;
        from = page.frames[page.frames.length - 1].t + 1e-6;
      }
    })().catch(() => { if (alive) setState((s) => ({ ...s, done: true })); });
    return () => { alive = false; };
  }, [sid]);
  return state;
}

/** Keep the speed chart's last minute in step with the playback position (cleared on a jump). */
function syncRing(ring: Ring, frames: Frame[], t: number, shownUntil: { current: number }) {
  if (t < shownUntil.current || t - shownUntil.current > HISTORY_S) {
    ring.clear();
    shownUntil.current = t - HISTORY_S;
  }
  const end = frameIndexAt(frames, t);
  for (let i = frameIndexAt(frames, shownUntil.current) + 1; i <= end; i++) {
    const car = frames[i].domains.own_car;
    if (car) ring.push(frames[i].t, car.speed_kph, car.rpm);
  }
  shownUntil.current = t;
}

function Controls({ detail, t, first, last, playing, speed, loading, onToggle, onSeek, onSpeed }: {
  detail: SessionDetail; t: number; first: number; last: number; playing: boolean; speed: number; loading: boolean;
  onToggle: () => void; onSeek: (t: number) => void; onSpeed: (s: number) => void;
}) {
  const gameName = useGameNames();
  return (
    <div className="banner session-banner playback-bar">
      <div className="banner-main">
        <Link className="back-link" to={`/sessions/${detail.id}`}><BackIcon />Session details</Link>
        <div className="banner-title">
          <Badge tone="info">Playback</Badge>
          <h1>{detail.track ?? "Unknown track"}</h1>
        </div>
        <div className="banner-meta">
          <span>{label(detail.session_type)}</span>
          <span>{gameName(detail.game_id)}</span>
          {loading ? <span>loading…</span> : null}
        </div>
      </div>
      <div className="playback-transport">
        <button type="button" className="primary play-button" onClick={onToggle}
                aria-label={playing ? "Pause" : t >= last ? "Replay" : "Play"} title={playing ? "Pause" : t >= last ? "Replay" : "Play"}>
          {playing ? <PauseIcon /> : <PlayIcon />}
        </button>
        <input type="range" className="playback-progress" aria-label="Playback position" min={first} max={last} step={0.5}
               value={t} onChange={(e) => onSeek(Number(e.target.value))} />
        <span className="muted playback-time">{elapsed(t - first)} / {elapsed(last - first)}</span>
        <select value={speed} onChange={(e) => onSpeed(Number(e.target.value))} aria-label="Playback speed">
          {SPEEDS.map((s) => <option key={s} value={s}>{s}×</option>)}
        </select>
      </div>
    </div>
  );
}

export function Playback() {
  const { sid } = useParams();
  const detail = useApi<SessionDetail>(sid ? `/api/sessions/${sid}` : null);
  const timeline = useApi<{ items: TimelineItem[] }>(sid ? `/api/sessions/${sid}/timeline` : null);
  const { frames, first, last, done } = useFrames(sid);
  const [store] = useState(() => create<LiveState>(() => ({ ...initialState })));
  const [ring] = useState(() => new Ring(1600, 2));
  const source = useMemo<DashSource>(() => ({ useStore: store as unknown as StoreHook, ring, mode: "playback" }), [store, ring]);
  const [t, setT] = useState<number | null>(null);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1);
  const shownUntil = useRef(-Infinity);

  const { events, turns } = useMemo(() => {
    const items = timeline.data?.items ?? [];
    return {
      events: items.filter((i): i is TimelineItem & { kind: "event" } => i.kind === "event") as RaceEvent[],
      turns: items.filter((i): i is TimelineItem & { kind: "turn" } => i.kind === "turn") as ConversationTurn[],
    };
  }, [timeline.data]);

  useEffect(() => {  // start at the beginning once the first frames are in
    if (t === null && first !== null) setT(first);
  }, [first, t]);

  useEffect(() => {  // the clock
    if (!playing || last === null) return;
    let prev = Date.now();
    const timer = setInterval(() => {
      const now = Date.now();
      const step = ((now - prev) / 1000) * speed;
      prev = now;
      setT((cur) => (cur === null ? cur : Math.min(last, cur + step)));
    }, TICK_MS);
    return () => clearInterval(timer);
  }, [playing, speed, last]);

  useEffect(() => {  // stop at the end
    if (playing && t !== null && last !== null && t >= last) setPlaying(false);
  }, [playing, t, last]);

  useEffect(() => {  // show the session as it was at t
    if (t === null || !detail.data) return;
    store.setState(stateAt(detail.data, frames, events, turns, t));
    syncRing(ring, frames, t, shownUntil);
  }, [t, frames, events, turns, detail.data, store, ring]);

  if (detail.error) return <div className="page"><p className="bad-text">{detail.error}</p></div>;
  if (!detail.data || first === null || last === null || t === null) {
    return <div className="page"><p className="muted">{done ? "This session has no samples to play back." : "Loading…"}</p></div>;
  }
  const toggle = () => {
    if (!playing && t >= last) setT(first);  // replay from the start
    setPlaying(!playing);
  };
  return (
    <DashContext.Provider value={source}>
      <Dashboard banner={
        <Controls detail={detail.data} t={t} first={first} last={last} playing={playing} speed={speed}
                  loading={!done} onToggle={toggle} onSeek={setT} onSpeed={setSpeed} />
      } />
    </DashContext.Provider>
  );
}
