// Live dashboard. Each card subscribes to only the domain it shows.

import { useEffect, useState } from "react";
import { TimeSeries, type SeriesSpec } from "../components/TimeSeries";
import { Badge, Card, Empty, Stat } from "../components/ui";
import { clock, DASH, label, lapTime, num } from "../lib/format";
import type { FlagType, TyreCorner } from "../lib/types";
import { useLive } from "../stores/live";
import { HISTORY_S, speedRpm } from "../stores/telemetry";

const SPEED_RPM: SeriesSpec[] = [
  { label: "Speed (km/h)", color: "var(--series-1)", scale: "kph" },
  { label: "RPM", color: "var(--series-2)", scale: "rpm" },
];

const FLAG_TONE: Partial<Record<FlagType, "good" | "warn" | "bad" | "info">> = {
  green: "good", yellow: "warn", double_yellow: "warn", red: "bad", blue: "info",
  black: "bad", orange: "bad", penalty: "warn", chequered: "info", white: "info",
};

function useNow(intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now() / 1000), intervalMs);
    return () => clearInterval(id);
  }, [intervalMs]);
  return now;
}

function SessionBanner() {
  const session = useLive((s) => s.session);
  const info = useLive((s) => s.domains.session);
  const heartbeat = useLive((s) => s.heartbeat);
  const now = useNow();
  const age = heartbeat ? Math.max(0, now - heartbeat.updated_at) : null;
  const live = heartbeat?.status === "running" && age !== null && age < 5;
  const tone = live ? "good" : heartbeat?.status === "waiting" ? "warn" : "idle";
  const text = !heartbeat ? "No sampler yet" : live ? "Telemetry live" : heartbeat.status === "running" ? "Telemetry stale" : label(heartbeat.status);
  return (
    <div className="banner">
      <Badge tone={tone}>{text}</Badge>
      {session ? (
        <>
          <strong>{info?.track_name ?? session.track ?? "Unknown track"}</strong>
          <span>{label(info?.session_type ?? session.session_type)}</span>
          <span className="muted">{session.game_id}</span>
          {info?.total_laps ? <span className="muted">{info.total_laps} laps</span> : null}
        </>
      ) : (
        <span className="muted">Start the sampler on the Processes page, then drive.</span>
      )}
    </div>
  );
}

function DriveCard() {
  const car = useLive((s) => s.domains.own_car);
  return (
    <Card title="Car" className="span-2">
      <div className="stats">
        <Stat label="Speed" value={num(car?.speed_kph, 0, " km/h")} />
        <Stat label="Gear" value={car?.gear === 0 ? "N" : car?.gear === -1 ? "R" : num(car?.gear)} />
        <Stat label="RPM" value={num(car?.rpm)} />
        <Stat label="TC / ABS" value={`${num(car?.tc_level)} / ${num(car?.abs_level)}`} />
        <Stat label="Brake bias" value={num(car?.brake_bias_pct, 1, "%")} />
        {car?.pit_limiter ? <Stat label="Pit limiter" value="ON" tone="warn" /> : null}
      </div>
      <TimeSeries ring={speedRpm} series={SPEED_RPM} windowS={HISTORY_S} />
    </Card>
  );
}

function LapCard() {
  const car = useLive((s) => s.domains.own_car);
  return (
    <Card title="Lap">
      <div className="stats">
        <Stat label="Position" value={car?.position ? `P${car.position}` : DASH} />
        <Stat label="Lap" value={num(car?.current_lap)} />
        <Stat label="Current" value={lapTime(car?.current_lap_time_ms)} tone={car?.current_lap_invalid ? "bad" : undefined} />
        <Stat label="Last" value={lapTime(car?.last_lap_time_ms)} />
        <Stat label="Best" value={lapTime(car?.best_lap_time_ms)} tone="good" />
        <Stat label="S1 / S2" value={`${lapTime(car?.sector1_time_ms)} / ${lapTime(car?.sector2_time_ms)}`} />
      </div>
      {car?.current_lap_invalid ? <p className="warn-text">Current lap invalid</p> : null}
    </Card>
  );
}

function FuelCard() {
  const fuel = useLive((s) => s.domains.fuel);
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

function Corner({ name, corner }: { name: string; corner: TyreCorner | undefined }) {
  const wear = corner?.wear_pct;
  const tone = wear === null || wear === undefined ? "" : wear > 70 ? "bad" : wear > 40 ? "warn" : "good";
  return (
    <div className={`tyre ${tone}`}>
      <span className="tyre-name">{name}</span>
      <span className="tyre-wear">{num(wear, 0, "%")}</span>
      <span className="muted">{num(corner?.surface_temp_c, 0, "°C")} · {num(corner?.pressure_psi, 1, " psi")}</span>
    </div>
  );
}

function TyresCard() {
  const tyres = useLive((s) => s.domains.tyres);
  return (
    <Card title="Tyres" extra={<span className="muted">{tyres?.visual_compound ?? tyres?.compound ?? ""} {tyres?.age_laps ? `· ${tyres.age_laps} laps` : ""}</span>}>
      <div className="tyre-grid">
        <Corner name="FL" corner={tyres?.fl} />
        <Corner name="FR" corner={tyres?.fr} />
        <Corner name="RL" corner={tyres?.rl} />
        <Corner name="RR" corner={tyres?.rr} />
      </div>
    </Card>
  );
}

function ConditionsCard() {
  const flags = useLive((s) => s.domains.flags);
  const weather = useLive((s) => s.domains.weather);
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

function StandingsCard() {
  const standings = useLive((s) => s.domains.standings);
  const entries = [...(standings?.entries ?? [])].sort((a, b) => a.position - b.position);
  return (
    <Card title="Standings" className="span-2 tall">
      {entries.length === 0 ? <Empty>No standings from this game yet.</Empty> : (
        <table className="table compact">
          <thead><tr><th>P</th><th>Driver</th><th>Lap</th><th>Last</th><th>Best</th><th>Gap</th><th>Int</th><th /></tr></thead>
          <tbody>
            {entries.map((e) => (
              <tr key={e.car_index} className={e.car_index === standings?.player_car_index ? "me" : ""}>
                <td>{e.position}</td>
                <td>{e.driver_name ?? `Car ${e.car_index}`}</td>
                <td>{e.current_lap}</td>
                <td>{lapTime(e.last_lap_ms)}</td>
                <td>{lapTime(e.best_lap_ms)}</td>
                <td>{e.position === 1 ? "" : num(e.gap_to_leader_s, 1, "s")}</td>
                <td>{e.position === 1 ? "" : num(e.gap_to_car_ahead_s, 1, "s")}</td>
                <td>{e.in_pits ? <Badge tone="info">PIT</Badge> : null}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Card>
  );
}

function EventsCard() {
  const events = useLive((s) => s.events);
  return (
    <Card title="Events" className="tall">
      {events.length === 0 ? <Empty>No events yet.</Empty> : (
        <ul className="feed">
          {[...events].reverse().map((ev) => (
            <li key={ev.id}>
              <span className="muted">{clock(ev.created_at)}{ev.lap !== null ? ` · L${ev.lap}` : ""}</span>
              <span className={ev.critical ? "bad-text" : ""}>{label(ev.type)}</span>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function RadioCard() {
  const turns = useLive((s) => s.turns);
  return (
    <Card title="Radio" className="tall">
      {turns.length === 0 ? <Empty>No radio yet. Start the agent and press your push-to-talk key.</Empty> : (
        <ul className="feed radio">
          {[...turns].reverse().map((turn) => (
            <li key={turn.id} className={turn.cancelled ? "cancelled" : ""}>
              <span className="muted">{clock(turn.created_at)} · {label(turn.turn_kind)}</span>
              {turn.text_in ? <span className="driver">{turn.text_in}</span> : null}
              {turn.text_out ? <span className="engineer">{turn.text_out}</span> : null}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

export function Dashboard() {
  return (
    <div className="page">
      <SessionBanner />
      <div className="grid">
        <DriveCard />
        <LapCard />
        <FuelCard />
        <TyresCard />
        <ConditionsCard />
        <StandingsCard />
        <EventsCard />
        <RadioCard />
      </div>
    </div>
  );
}
