// A finished session as the engineer saw it at the end: its race summary tool, run on that session.

import { useApi } from "../lib/api";
import { label, num } from "../lib/format";
import { Card, Stat } from "./ui";

type Section = Record<string, unknown> | null | undefined;
interface Summary {
  session?: Section;
  position_and_gaps?: Section;
  tyres?: Section;
  fuel?: Section;
  conditions?: Section;
  strategy?: Section;
}

const n = (v: unknown) => (typeof v === "number" ? v : null);
const s = (v: unknown) => (typeof v === "string" ? v : null);
const car = (v: unknown) => (v && typeof v === "object" ? (v as Record<string, unknown>) : null);

function damage(strategy: Section): string | null {
  const parts = [["front-left wing", strategy?.wing_damage_fl_pct], ["front-right wing", strategy?.wing_damage_fr_pct]]
    .filter(([, pct]) => n(pct))
    .map(([where, pct]) => `${where} ${num(n(pct), 0, "%")}`);
  return parts.length ? parts.join(", ") : null;
}

export function SessionDebrief({ sid }: { sid: number }) {
  const summary = useApi<{ available: boolean; data: Summary | null; reason: string | null }>(`/api/sessions/${sid}/summary`);
  if (!summary.data) return null;
  if (!summary.data.available || !summary.data.data) {
    return <Card title="Engineer's summary"><p className="muted">{summary.data.reason ?? "Not available for this session."}</p></Card>;
  }
  const { position_and_gaps: pos, tyres, fuel, conditions, strategy } = summary.data.data;
  const ahead = car(pos?.car_ahead);
  const behind = car(pos?.car_behind);
  const wear = car(tyres?.wear_summary);
  const hurt = damage(strategy);
  return (
    <Card title="Engineer's summary" extra={<span className="muted small">as the engineer saw it at the end</span>}>
      <div className="stats-row">
        <Stat label="Position" value={n(pos?.position) ? `P${n(pos?.position)}` : "–"} />
        {ahead ? <Stat label="Behind" value={`${s(ahead.driver_name) ?? "car"} · ${num(n(pos?.gap_ahead_s), 1, " s")}`} /> : null}
        {behind ? <Stat label="Ahead of" value={`${s(behind.driver_name) ?? "car"} · ${num(n(pos?.gap_behind_s), 1, " s")}`} /> : null}
        <Stat label="Pit stops" value={num(n(strategy?.pit_stops))} />
        <Stat label="Tyres" value={`${label(s(tyres?.compound))} · ${num(n(tyres?.age_laps))} laps`} />
        {wear ? <Stat label="Most worn" value={`${s(wear.max_wear_corner)?.toUpperCase() ?? ""} ${num(n(wear.max_wear_pct), 0, "%")}`} /> : null}
        <Stat label="Fuel left" value={`${num(n(fuel?.fuel_in_tank_kg), 1, " kg")} · ${num(n(fuel?.burn_per_lap_kg), 2, " kg/lap")}`} />
        {hurt ? <Stat label="Damage" value={hurt} tone="warn" /> : null}
        <Stat label="Conditions" value={`${label(s(conditions?.weather_condition))} · ${num(n(conditions?.air_temp_c), 0, "°")} / ${num(n(conditions?.track_temp_c), 0, "°")}`} />
      </div>
      <details>
        <summary className="muted small">Everything the summary tool returns</summary>
        <pre className="tool-result">{JSON.stringify(summary.data.data, null, 2)}</pre>
      </details>
    </Card>
  );
}
