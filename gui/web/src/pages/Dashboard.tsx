// Live dashboard. Each card subscribes to only the domain it shows.

import { type ReactNode, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { SessionTable } from "../components/SessionTable";
import { TimeSeries, type SeriesSpec } from "../components/TimeSeries";
import { TrackMap } from "../components/TrackMap";
import { Badge, Card, Empty, Stat } from "../components/ui";
import { api, useApi } from "../lib/api";
import { clock, DASH, dateTime, label, lapTime, num } from "../lib/format";
import { useGameNames } from "../lib/games";
import { bestSectors, lapSectors, liveSectors, type SectorMark, sectorMarks, sessionBestSectors } from "../lib/sectors";
import { mixedCompounds } from "../lib/tyres";
import { useNow } from "../lib/useNow";
import type { FlagType, Lap, PitEstimate, SessionSummary, TrackOutline, TyreCorner } from "../lib/types";
import { useDash, useDashSource } from "../lib/dash";
import { isSessionLive, useIsHost } from "../stores/live";
import { HISTORY_S } from "../stores/telemetry";

const SPEED_RPM: SeriesSpec[] = [
  { label: "Speed (km/h)", color: "var(--series-1)", scale: "kph" },
  { label: "RPM", color: "var(--series-2)", scale: "rpm" },
];

const FLAG_TONE: Partial<Record<FlagType, "good" | "warn" | "bad" | "info">> = {
  green: "good", yellow: "warn", double_yellow: "warn", red: "bad", blue: "info",
  black: "bad", orange: "bad", penalty: "warn", chequered: "info", white: "info",
};


/** Whether to show the session as being driven: live now, or being played back. */
function useIsLive(): boolean {
  const session = useDash((s) => s.session);
  const heartbeat = useDash((s) => s.heartbeat);
  const now = useNow();
  return useDashSource().mode === "playback" || isSessionLive(session, heartbeat, now);
}

/** Start the sampler on the live game from the banner (the Processes page is under Debug). */
function StartSampler() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const start = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.post("/api/processes/sampler/start", { mode: "live" });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="banner-cta">
      {error ? <span className="bad-text small">{error}</span> : <span className="muted">The sampler is not running.</span>}
      <button type="button" className="primary" disabled={busy} onClick={() => void start()}>
        {busy ? "Starting…" : "Start the sampler"}
      </button>
    </div>
  );
}

function SessionBanner({ live }: { live: boolean }) {
  const isHost = useIsHost();
  const session = useDash((s) => s.session);
  const info = useDash((s) => s.domains.session);
  const heartbeat = useDash((s) => s.heartbeat);
  const gameName = useGameNames();
  const samplerUp = heartbeat?.status === "waiting" || heartbeat?.status === "running";
  // After a session ends the sampler keeps listening, and in the game's menus each input flips
  // its heartbeat between waiting and running: that must not change what the banner says.
  const between = samplerUp && session?.ended_at != null;
  const tone = live ? "good" : between ? "idle" : heartbeat?.status === "waiting" ? "warn" : "idle";
  const text = live ? "Live"
    : between ? "Waiting for the next session"
    : heartbeat?.status === "waiting" ? "Waiting for the game"
    : heartbeat?.status === "running" ? "Telemetry stale"
    : "No active session";
  return (
    <div className="banner session-banner">
      <div className="banner-main">
        <div className="banner-title">
          <Badge tone={tone} live={live}>{text}</Badge>
          <h1>{session ? info?.track_name ?? session.track ?? "Unknown track" : "AI Race Engineer"}</h1>
        </div>
        {session ? (
          <div className="banner-meta">
            {live ? null : <span>Last session</span>}
            <span>{label(info?.session_type ?? session.session_type)}</span>
            <span>{gameName(session.game_id)}</span>
            {info?.total_laps ? <span>{info.total_laps} laps</span> : null}
            {live ? null : <span>{session.ended_at ? `ended ${dateTime(session.ended_at)}` : `started ${dateTime(session.started_at)}`}</span>}
          </div>
        ) : null}
      </div>
      {live || samplerUp || !isHost ? null : <StartSampler />}
    </div>
  );
}

const RECENT = 5;

function RecentSessions() {
  const sessionId = useDash((s) => s.session?.id);
  const endedAt = useDash((s) => s.session?.ended_at);
  const profile = useDash((s) => s.dbProfile);
  const [items, setItems] = useState<SessionSummary[] | null>(null);

  // Not on every heartbeat: in the game's menus the sampler flips between waiting and running.
  useEffect(() => {
    api.get<{ items: SessionSummary[] }>(`/api/sessions?limit=${RECENT}`)
      .then((r) => setItems(r.items))
      .catch(() => setItems([]));
  }, [sessionId, endedAt, profile]);

  return (
    <Card title="Recent sessions" extra={<Link to="/sessions">All sessions</Link>}>
      {items === null ? null : items.length === 0
        ? <Empty>No sessions yet. Start the sampler, then drive.</Empty>
        : <SessionTable items={items} />}
    </Card>
  );
}

function DriveCard() {
  const car = useDash((s) => s.domains.own_car);
  const { ring } = useDashSource();
  return (
    <Card title="Car" className="area-car">
      <div className="stats">
        <Stat label="Speed" value={<>{num(car?.speed_kph, 0)}<span className="unit"> km/h</span></>} big />
        <Stat label="Gear" value={car?.gear === 0 ? "N" : car?.gear === -1 ? "R" : num(car?.gear)} big />
        <Stat label="RPM" value={num(car?.rpm)} />
        <Stat label="TC / ABS" value={`${num(car?.tc_level)} / ${num(car?.abs_level)}`} />
        <Stat label="Brake bias" value={num(car?.brake_bias_pct, 1, "%")} />
        {car?.pit_limiter ? <Stat label="Pit limiter" value="ON" tone="warn" /> : null}
      </div>
      <TimeSeries ring={ring} series={SPEED_RPM} windowS={HISTORY_S} />
    </Card>
  );
}

function secs(ms: number | null): string {
  return ms === null ? DASH : (ms / 1000).toFixed(ms < 60000 ? 3 : 1);
}

/** This lap's sectors (the one being driven counts up) and the last completed lap's. */
function Sectors() {
  const car = useDash((s) => s.domains.own_car);
  const sid = useDash((s) => s.session?.id);
  // Refetch when a lap completes (the last lap time changes): the sampler has stored its sectors by then.
  const laps = useApi<{ items: Lap[] }>(sid ? `/api/sessions/${sid}/laps?after=${car?.last_lap_time_ms ?? 0}` : null);
  // The newest completed lap before the one being driven (a playback has every lap stored already).
  const current = car?.current_lap;
  const completed = (laps.data?.items ?? []).filter((l) => current == null || l.lap_number < current);
  const last = completed.at(-1);
  const live = liveSectors(car);
  const done = lapSectors(last);
  // Purple: the session's fastest by anyone (F1 reports every car's); green: a personal best,
  // against the laps before it. The last lap's lose their colour once this lap beats them.
  const sessionBest = sessionBestSectors(useDash((s) => s.domains.standings));
  const liveValid = !car?.current_lap_invalid;
  const liveDone = live.map((s) => (s.running ? null : s.ms));
  const liveMarks = sectorMarks(liveDone, bestSectors(completed), sessionBest, liveValid);
  const lastMarks: SectorMark[] = last
    ? sectorMarks(done, bestSectors(completed.filter((l) => l.lap_number < last.lap_number)), sessionBest, last.is_valid,
                  liveValid ? liveDone : undefined)
    : [null, null, null];
  const tone = (mark: SectorMark, running = false) => (running ? "running" : mark ?? "");
  return (
    <table className="sectors">
      <thead><tr><th /><th>S1</th><th>S2</th><th>S3</th></tr></thead>
      <tbody>
        <tr>
          <th>This lap</th>
          {live.map((s, i) => <td key={i} className={tone(liveMarks[i], s.running)}>{secs(s.ms)}</td>)}
        </tr>
        <tr>
          <th>Last lap{last ? ` (L${last.lap_number})` : ""}</th>
          {done.map((ms, i) => <td key={i} className={tone(lastMarks[i])}>{secs(ms)}</td>)}
        </tr>
      </tbody>
    </table>
  );
}

function LapCard() {
  const car = useDash((s) => s.domains.own_car);
  const totalLaps = useDash((s) => s.domains.session?.total_laps);
  return (
    <Card title="Timing" className="area-timing">
      <div className="lap-big">
        <Stat label="Position" value={car?.position ? `P${car.position}` : DASH} big />
        <Stat label="Lap" value={<>{num(car?.current_lap)}{totalLaps ? <span className="muted small"> / {totalLaps}</span> : null}</>} big />
      </div>
      <div className="lap-times">
        <Stat label="Current" value={lapTime(car?.current_lap_time_ms)} tone={car?.current_lap_invalid ? "bad" : undefined} />
        <Stat label="Last" value={lapTime(car?.last_lap_time_ms)} />
        <Stat label="Best" value={lapTime(car?.best_lap_time_ms)} tone="good" />
      </div>
      <Sectors />
      {car?.current_lap_invalid ? <p className="warn-text">Current lap invalid</p> : null}
    </Card>
  );
}

function FuelCard() {
  const fuel = useDash((s) => s.domains.fuel);
  const margin = fuel?.fuel_margin_laps;
  return (
    <Card title="Fuel">
      <div className="stats">
        <Stat label="In tank" value={num(fuel?.fuel_in_tank_kg, 1, " kg")} />
        <Stat label="Laps left" value={num(fuel?.fuel_remaining_laps, 1)} />
        <Stat label="Margin" value={num(margin, 1, " laps")}
              tone={margin === null || margin === undefined ? undefined : margin < 0 ? "bad" : margin < 1 ? "warn" : "good"} />
        {fuel?.virtual_energy_pct !== null && fuel?.virtual_energy_pct !== undefined
          ? <Stat label="Virtual energy" value={num(fuel.virtual_energy_pct, 0, "%")} /> : null}
      </div>
    </Card>
  );
}

function Corner({ name, corner, compound }: { name: string; corner: TyreCorner | undefined; compound?: string | null }) {
  const wear = corner?.wear_pct;
  const tone = wear === null || wear === undefined ? "" : wear > 70 ? "bad" : wear > 40 ? "warn" : "good";
  return (
    <div className={`tyre ${tone}`}>
      <span className="tyre-head">
        <span className="tyre-name">{name}</span>
        {compound !== undefined ? <span className="tyre-compound">{compound ?? "?"}</span> : null}
      </span>
      <span className="tyre-wear">{num(wear, 0, "%")}</span>
      <div className="bar" role="meter" aria-label={`${name} wear`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={wear ?? undefined}>
        <span style={{ width: `${Math.max(0, Math.min(100, wear ?? 0))}%` }} />
      </div>
      <span className="muted">{num(corner?.surface_temp_c, 0, "°C")} · {num(corner?.pressure_psi, 1, " psi")}</span>
    </div>
  );
}

export function TyresCard() {
  const tyres = useDash((s) => s.domains.tyres);
  // A mixed set names its compound on each corner; the card's corner only says it is mixed.
  const mixed = mixedCompounds(tyres);
  const compound = mixed ? "mixed" : tyres?.visual_compound ?? tyres?.compound ?? "";
  const age = tyres?.age_laps ? `${tyres.age_laps} laps` : "";
  return (
    <Card title="Tyres" className="area-tyres" extra={<span className="muted">{[compound, age].filter(Boolean).join(" · ")}</span>}>
      <div className="tyre-grid">
        <Corner name="FL" corner={tyres?.fl} compound={mixed?.fl} />
        <Corner name="FR" corner={tyres?.fr} compound={mixed?.fr} />
        <Corner name="RL" corner={tyres?.rl} compound={mixed?.rl} />
        <Corner name="RR" corner={tyres?.rr} compound={mixed?.rr} />
      </div>
    </Card>
  );
}

function ConditionsCard() {
  const flags = useDash((s) => s.domains.flags);
  const weather = useDash((s) => s.domains.weather);
  const flag = flags?.flag ?? "none";
  return (
    <Card title="Track">
      <div className="stats">
        <Stat label="Flag" value={flag === "none" ? DASH : <Badge tone={FLAG_TONE[flag] ?? "idle"}>{label(flag)}</Badge>} />
        <Stat label="Safety car" value={flags?.safety_car && flags.safety_car !== "none" ? <Badge tone="warn">{flags.safety_car.toUpperCase()}</Badge> : DASH} />
        <Stat label="Air / track" value={`${num(weather?.air_temp_c, 0, "°")} / ${num(weather?.track_temp_c, 0, "°")}`} />
        <Stat label="Weather" value={label(weather?.weather_condition)} />
        {weather?.rain_pct ? <Stat label="Rain" value={num(weather.rain_pct, 0, "%")} tone="warn" /> : null}
      </div>
    </Card>
  );
}

const PIT_ESTIMATE_EVERY_MS = 3000;

/** The engineer's pit rejoin estimate, refreshed every few seconds while a session is live. */
function usePitEstimate(live: boolean): PitEstimate | null {
  const [estimate, setEstimate] = useState<PitEstimate | null>(null);
  useEffect(() => {
    if (!live) {
      setEstimate(null);
      return;
    }
    let alive = true;
    const load = () => api.get<{ available: boolean; data: PitEstimate | null }>("/api/live/pit-estimate")
      .then((r) => { if (alive) setEstimate(r.available ? r.data : null); })
      .catch(() => { if (alive) setEstimate(null); });
    load();
    const timer = setInterval(load, PIT_ESTIMATE_EVERY_MS);
    return () => { alive = false; clearInterval(timer); };
  }, [live]);
  return estimate;
}

function PitLine({ estimate }: { estimate: PitEstimate }) {
  const ahead = estimate.car_ahead;
  const behind = estimate.car_behind;
  const name = (c: NonNullable<PitEstimate["car_ahead"]>) => c.driver_name ?? `Car ${c.car_index}`;
  return (
    <p className="small pit-line" title={`Pit lane ${estimate.breakdown.drive_through_s} s, `
      + `in the box ${estimate.breakdown.stationary_s} s (${estimate.breakdown.stationary_source})`
      + (estimate.breakdown.penalties_s ? `, penalties ${estimate.breakdown.penalties_s} s` : "")}>
      <strong>Pit now → P{estimate.estimated_position}</strong>
      <span className="muted"> · loses {estimate.total_time_lost_s.toFixed(0)} s</span>
      {ahead ? <span className="muted"> · {ahead.gap_s.toFixed(1)} s behind {name(ahead)}</span> : null}
      {behind ? <span className="muted"> · {behind.gap_s.toFixed(1)} s ahead of {name(behind)}</span> : null}
    </p>
  );
}

/** The track's real outline, asked for again each lap (the first clean lap makes one). */
function useOutline(): TrackOutline | null {
  const session = useDash((s) => s.session);
  const lap = useDash((s) => s.domains.own_car?.current_lap ?? 0);
  const path = session?.track
    ? `/api/tracks/outline?${new URLSearchParams({ game_id: session.game_id, track: session.track, lap: String(lap) })}`
    : null;
  return useApi<TrackOutline>(path).data;
}

function TrackMapCard() {
  // The pit estimate is about the race happening now: not for a playback.
  const showing = useIsLive();
  const live = useDashSource().mode === "live" && showing;
  const outline = useOutline();
  const recorded = useDash((s) => s.domains.standings);
  const car = useDash((s) => s.domains.own_car);
  const trackLength = useDash((s) => s.domains.session?.track_length_m);
  // Without standings (a session recorded before samples kept them, or a game that sends none),
  // still show the player's own car.
  const standings = recorded?.entries.length || car?.lap_distance_m == null ? recorded : {
    player_car_index: 0,
    entries: [{
      car_index: 0, driver_name: "You", position: car.position ?? 0, current_lap: car.current_lap ?? 0,
      lap_distance_m: car.lap_distance_m, last_lap_ms: car.last_lap_time_ms, best_lap_ms: car.best_lap_time_ms,
      gap_to_leader_s: null, gap_to_car_ahead_s: null, in_pits: Boolean(car.in_pits), tyre_compound: null, pit_stops: null,
    }],
  };
  const zones = useDash((s) => s.domains.flags?.marshal_zones);
  const estimate = usePitEstimate(live);
  const ghost = estimate?.rejoin_lap_distance_m != null
    ? { distanceM: estimate.rejoin_lap_distance_m, label: `P${estimate.estimated_position}` } : null;
  const map = (shape: TrackOutline | null) => (
    <TrackMap standings={standings} trackLengthM={trackLength} zones={zones} ghost={ghost} outline={shape} />
  );
  return (
    <Card title="Track map" className="area-map" extra={
      <span className="muted small" title={outline ? `Drawn from your lap ${outline.lap_number} (${lapTime(outline.lap_time_ms)})` : undefined}>
        {outline ? "circuit from your fastest clean lap" : "schematic until a clean lap"}
      </span>
    }>
      {outline ? (
        // The circuit shows where the cars are; the ring shows the gaps between them at a glance.
        <div className="track-maps">
          <figure>{map(outline)}<figcaption>Circuit</figcaption></figure>
          <figure>{map(null)}<figcaption>Lap ring</figcaption></figure>
        </div>
      ) : map(null)}
      {estimate ? <PitLine estimate={estimate} /> : null}
    </Card>
  );
}

function StandingsCard() {
  const standings = useDash((s) => s.domains.standings);
  const playback = useDashSource().mode === "playback";
  const entries = [...(standings?.entries ?? [])].sort((a, b) => a.position - b.position);
  const bests = entries.map((e) => e.best_lap_ms).filter((ms): ms is number => !!ms);
  const fastest = bests.length ? Math.min(...bests) : null;  // purple, as the session's fastest lap
  return (
    <Card title="Standings" className="area-standings">
      {entries.length === 0 ? (
        <Empty>{playback ? "This session was recorded without standings: older samplers did not keep them."
          : "No standings from this game yet."}</Empty>
      ) : (
        // The wrapper scrolls, not the card: the sticky header then sits at its top edge with
        // nothing scrolling past above it.
        <div className="table-wrap">
        <table className="table compact">
          <thead><tr><th>P</th><th>Driver</th><th>Lap</th><th>Last</th><th>Best</th><th>Gap</th><th>Int</th><th /></tr></thead>
          <tbody>
            {entries.map((e) => (
              <tr key={e.car_index} className={e.car_index === standings?.player_car_index ? "me" : ""}>
                <td>{e.position}</td>
                <td>{e.driver_name ?? `Car ${e.car_index}`}</td>
                <td>{e.current_lap}</td>
                <td>{lapTime(e.last_lap_ms)}</td>
                <td className={e.best_lap_ms && e.best_lap_ms === fastest ? "best" : ""}>{lapTime(e.best_lap_ms)}</td>
                <td>{e.position === 1 ? "" : num(e.gap_to_leader_s, 1, "s")}</td>
                <td>{e.position === 1 ? "" : num(e.gap_to_car_ahead_s, 1, "s")}</td>
                <td>{e.in_pits ? <Badge tone="info">PIT</Badge> : null}</td>
              </tr>
            ))}
          </tbody>
        </table>
        </div>
      )}
    </Card>
  );
}

function EventsCard() {
  const events = useDash((s) => s.events);
  return (
    <Card title="Events" className="scroll">
      {events.length === 0 ? <Empty>No events yet.</Empty> : (
        <ul className="feed">
          {[...events].reverse().map((ev) => (
            <li key={ev.id} className={ev.critical ? "critical" : ""}>
              <span className="meta">{clock(ev.created_at)}{ev.lap !== null ? ` · L${ev.lap}` : ""}</span>
              <span className={ev.critical ? "bad-text" : ""}>{label(ev.type)}</span>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function RadioCard() {
  const turns = useDash((s) => s.turns);
  return (
    <Card title="Radio" className="scroll">
      {turns.length === 0 ? <Empty>No radio yet. Start the engineer and press your push-to-talk key.</Empty> : (
        <ul className="feed radio">
          {[...turns].reverse().map((turn) => (
            <li key={turn.id} className={turn.cancelled ? "cancelled" : ""}>
              <span className="meta">{clock(turn.created_at)} · {label(turn.turn_kind)}</span>
              {turn.text_in ? <span className="driver">{turn.text_in}</span> : null}
              {turn.text_out ? <span className="engineer">{turn.text_out}</span> : null}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

/** The dashboard's cards; ``banner`` replaces the live session banner (the playback controls). */
export function Dashboard({ banner }: { banner?: ReactNode } = {}) {
  const live = useIsLive();
  const isHost = useIsHost();
  return (
    <div className="page">
      {banner ?? <SessionBanner live={live} />}
      {live ? null : <RecentSessions />}
      {live ? null : <h2 className="section-title">Where the last session ended</h2>}
      <div className={live ? "dash" : "dash last-session"}>
        <LapCard />
        <DriveCard />
        <div className="stack area-side">
          <FuelCard />
          <ConditionsCard />
        </div>
        <TyresCard />
        <TrackMapCard />
        <StandingsCard />
        <div className="stack area-feed">
          <EventsCard />
          {isHost ? <RadioCard /> : null}
        </div>
      </div>
    </div>
  );
}
