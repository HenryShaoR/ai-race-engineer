// A past session's sampled telemetry (about two samples a second): preset charts over the
// session or one lap, and two laps overlaid by distance into the lap.

import { useMemo, useState } from "react";
import { useApi } from "../lib/api";
import { lapTime } from "../lib/format";
import type { Lap, SampleColumns } from "../lib/types";
import { Chart, type ChartSeries } from "./Chart";

const CORNERS = [["fl", "FL", "var(--series-1)"], ["fr", "FR", "var(--series-2)"],
                 ["rl", "RL", "var(--series-3)"], ["rr", "RR", "var(--series-4)"]] as const;
const corners = (key: string, digits = 1) =>
  CORNERS.map(([c, name, color]) => ({ field: `tyres.${c}.${key}`, label: name, color, digits }));

interface Preset {
  title: string;
  series: { field: string; label: string; color: string; digits?: number; scale?: string }[];
}

export const PRESETS: Record<string, Preset> = {
  speed: { title: "Speed", series: [{ field: "own_car.speed_kph", label: "Speed (km/h)", color: "var(--series-1)", digits: 0 }] },
  fuel: { title: "Fuel", series: [{ field: "fuel.fuel_in_tank_kg", label: "Fuel (kg)", color: "var(--series-2)", digits: 2 }] },
  wear: { title: "Tyre wear", series: corners("wear_pct") },
  temps: { title: "Tyre temperature", series: corners("surface_temp_c", 0) },
  pressures: { title: "Tyre pressure", series: corners("pressure_psi", 2) },
  brakes: { title: "Brake temperature", series: corners("brake_temp_c", 0) },
  position: { title: "Position", series: [{ field: "own_car.position", label: "Position", color: "var(--series-1)", digits: 0 }] },
  weather: { title: "Weather", series: [
    { field: "weather.track_temp_c", label: "Track (°C)", color: "var(--series-2)" },
    { field: "weather.air_temp_c", label: "Air (°C)", color: "var(--series-1)" },
    { field: "weather.rain_pct", label: "Rain (%)", color: "var(--series-3)", scale: "pct", digits: 0 },
  ] },
};

function samplesUrl(sid: number, fields: string[], lap: number | null): string {
  const q = new URLSearchParams({ fields: fields.join(","), max_points: "3000" });
  if (lap !== null) q.set("lap", String(lap));
  return `/api/sessions/${sid}/samples?${q}`;
}

function PresetChart({ sid, preset, lap }: { sid: number; preset: Preset; lap: number | null }) {
  const { data, error } = useApi<SampleColumns>(samplesUrl(sid, preset.series.map((s) => s.field), lap));
  const series = useMemo<ChartSeries[]>(
    () => preset.series.map((s) => ({ ...s, values: data?.fields[s.field] ?? [] })), [preset, data]);
  if (error) return <p className="bad-text">{error}</p>;
  if (!data) return <p className="muted">Loading…</p>;
  return <Chart x={data.recorded_at} series={series} time />;
}

/** Two laps' speed against distance into the lap, on one shared x axis. */
export function overlayByDistance(a: SampleColumns, b: SampleColumns): { x: number[]; ya: (number | null)[]; yb: (number | null)[] } {
  const points = (cols: SampleColumns) => (cols.fields["own_car.lap_distance_m"] ?? [])
    .map((d, i) => [d, cols.fields["own_car.speed_kph"]?.[i] ?? null] as const)
    .filter((p): p is readonly [number, number | null] => p[0] !== null && p[0] >= 0);
  const pa = new Map(points(a).map(([d, v]) => [Math.round(d), v]));
  const pb = new Map(points(b).map(([d, v]) => [Math.round(d), v]));
  const x = [...new Set([...pa.keys(), ...pb.keys()])].sort((m, n) => m - n);
  return { x, ya: x.map((d) => pa.get(d) ?? null), yb: x.map((d) => pb.get(d) ?? null) };
}

function LapCompare({ sid, laps }: { sid: number; laps: Lap[] }) {
  const timed = laps.filter((l) => l.lap_time_ms);
  const best = timed.filter((l) => l.is_valid).sort((m, n) => (m.lap_time_ms ?? 0) - (n.lap_time_ms ?? 0))[0];
  const [lapA, setLapA] = useState<number | null>(best?.lap_number ?? timed[0]?.lap_number ?? null);
  const [lapB, setLapB] = useState<number | null>(timed[timed.length - 1]?.lap_number ?? null);
  const fields = ["own_car.speed_kph", "own_car.lap_distance_m"];
  const a = useApi<SampleColumns>(lapA === null ? null : samplesUrl(sid, fields, lapA));
  const b = useApi<SampleColumns>(lapB === null ? null : samplesUrl(sid, fields, lapB));
  const chart = useMemo(() => {
    if (!a.data || !b.data) return null;
    const { x, ya, yb } = overlayByDistance(a.data, b.data);
    const series: ChartSeries[] = [
      { label: `Lap ${lapA} (km/h)`, color: "var(--series-1)", values: ya, digits: 0 },
      { label: `Lap ${lapB} (km/h)`, color: "var(--series-2)", values: yb, digits: 0 },
    ];
    return { x, series };
  }, [a.data, b.data, lapA, lapB]);
  if (timed.length === 0) return null;
  const pick = (value: number | null, set: (n: number) => void) => (
    <select value={value ?? ""} onChange={(e) => set(Number(e.target.value))}>
      {timed.map((l) => <option key={l.lap_number} value={l.lap_number}>Lap {l.lap_number} · {lapTime(l.lap_time_ms)}{l.is_valid ? "" : " (invalid)"}</option>)}
    </select>
  );
  return (
    <div>
      <h2>Compare laps</h2>
      <div className="chart-controls">{pick(lapA, setLapA)} vs {pick(lapB, setLapB)}</div>
      {chart ? <Chart x={chart.x} series={chart.series} xLabel="Distance into the lap (m)" /> : <p className="muted">Loading…</p>}
      <p className="muted small">Speed is sampled about twice a second, so corners show as a rough outline.</p>
    </div>
  );
}

export function TelemetryTab({ sid, laps }: { sid: number; laps: Lap[] }) {
  const [preset, setPreset] = useState("speed");
  const [lap, setLap] = useState<number | null>(null);
  return (
    <>
      <div className="chart-controls">
        <span className="segmented">
          {Object.entries(PRESETS).map(([key, p]) => (
            <button key={key} className={preset === key ? "on" : ""} onClick={() => setPreset(key)}>{p.title}</button>
          ))}
        </span>
        <select value={lap ?? ""} onChange={(e) => setLap(e.target.value ? Number(e.target.value) : null)}>
          <option value="">Whole session</option>
          {laps.map((l) => <option key={l.lap_number} value={l.lap_number}>Lap {l.lap_number}</option>)}
        </select>
      </div>
      <PresetChart sid={sid} preset={PRESETS[preset]} lap={lap} />
      <LapCompare sid={sid} laps={laps} />
    </>
  );
}
