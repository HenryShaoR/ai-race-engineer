// A past session's telemetry: preset charts over the session or one lap, shaded where DRS,
// the pit lane, a yellow flag or the safety car affected the lap, and two laps compared by
// distance into the lap. Pedals and ERS come from the 10 Hz trace; the rest from the 2 Hz samples.

import { useMemo, useState } from "react";
import { useApi } from "../lib/api";
import { lapTime } from "../lib/format";
import { overlayByDistance, presentKinds, statusBands } from "../lib/traces";
import type { Lap, SampleColumns } from "../lib/types";
import { Chart, type Band, type ChartSeries } from "./Chart";

const CORNERS = [["fl", "FL", "var(--series-1)"], ["fr", "FR", "var(--series-2)"],
                 ["rl", "RL", "var(--series-3)"], ["rr", "RR", "var(--series-4)"]] as const;

interface PresetSeries {
  field: string;
  label: string;
  color: string;
  digits?: number;
  scale?: string;
  /** Applied to each value (e.g. J -> MJ). */
  map?: (v: number) => number;
}

interface Preset {
  title: string;
  /** "traces": the 10 Hz trace (pedals, ERS); "samples": the 2 Hz domain snapshots. */
  source: "traces" | "samples";
  series: PresetSeries[];
  yRange?: [number, number];
}

const corners = (key: string, digits = 1): PresetSeries[] =>
  CORNERS.map(([c, name, color]) => ({ field: `tyres.${c}.${key}`, label: name, color, digits }));

export const PRESETS = {
  speed: { title: "Speed", source: "traces", series: [{ field: "speed_kph", label: "Speed (km/h)", color: "var(--series-1)", digits: 0 }] },
  pedals: { title: "Pedals", source: "traces", yRange: [0, 100], series: [
    { field: "throttle_pct", label: "Throttle (%)", color: "var(--series-3)", digits: 0 },
    { field: "brake_pct", label: "Brake (%)", color: "var(--bad)", digits: 0 },
  ] },
  ers: { title: "ERS", source: "traces", series: [
    { field: "ers_store_pct", label: "Battery (%)", color: "var(--series-1)", digits: 0 },
    { field: "ers_deployed_j", label: "Deployed this lap (MJ)", color: "var(--series-2)", digits: 2, scale: "mj", map: (j) => j / 1e6 },
  ] },
  fuel: { title: "Fuel", source: "samples", series: [{ field: "fuel.fuel_in_tank_kg", label: "Fuel (kg)", color: "var(--series-2)", digits: 2 }] },
  wear: { title: "Tyre wear", source: "samples", series: corners("wear_pct") },
  temps: { title: "Tyre temperature", source: "samples", series: corners("surface_temp_c", 0) },
  pressures: { title: "Tyre pressure", source: "samples", series: corners("pressure_psi", 2) },
  brakes: { title: "Brake temperature", source: "samples", series: corners("brake_temp_c", 0) },
  position: { title: "Position", source: "samples", series: [{ field: "own_car.position", label: "Position", color: "var(--series-1)", digits: 0 }] },
  weather: { title: "Weather", source: "samples", series: [
    { field: "weather.track_temp_c", label: "Track (°C)", color: "var(--series-2)" },
    { field: "weather.air_temp_c", label: "Air (°C)", color: "var(--series-1)" },
    { field: "weather.rain_pct", label: "Rain (%)", color: "var(--series-3)", scale: "pct", digits: 0 },
  ] },
} satisfies Record<string, Preset>;
type PresetKey = keyof typeof PRESETS;

function query(base: string, params: Record<string, string | number | null>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== null) q.set(k, String(v));
  return `${base}?${q}`;
}

const tracesUrl = (sid: number, lap: number | null) => query(`/api/sessions/${sid}/traces`, { lap, max_points: 6000 });
const samplesUrl = (sid: number, fields: string[], lap: number | null) =>
  query(`/api/sessions/${sid}/samples`, { fields: fields.join(","), lap, max_points: 3000 });

function seriesOf(preset: Preset, cols: SampleColumns): ChartSeries[] {
  return preset.series.map((s) => ({
    label: s.label, color: s.color, digits: s.digits, scale: s.scale,
    values: (cols.fields[s.field] ?? []).map((v) => (v === null ? null : s.map ? s.map(v) : v)),
  }));
}

function BandLegend({ status, note }: { status: (number | null)[]; note?: string }) {
  const kinds = presentKinds(status);
  if (!kinds.length && !note) return null;
  return (
    <div className="band-legend">
      {kinds.map((k) => <span key={k.bit}><i style={{ background: k.color }} />{k.label}</span>)}
      {note ? <span className="muted">{note}</span> : null}
    </div>
  );
}

/** A lap picker; the session's fastest valid lap is marked in purple. */
export function LapSelect({ laps, value, fastest, onChange, wholeSession }: {
  laps: Lap[]; value: number | null; fastest: number | null; onChange: (lap: number | null) => void; wholeSession?: boolean;
}) {
  return (
    <select className={value !== null && value === fastest ? "fastest" : ""} value={value ?? ""}
            onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)}>
      {wholeSession ? <option value="">Whole session</option> : null}
      {laps.map((l) => (
        <option key={l.lap_number} value={l.lap_number} className={l.lap_number === fastest ? "fastest" : ""}>
          Lap {l.lap_number}{l.lap_time_ms ? ` · ${lapTime(l.lap_time_ms)}` : ""}
          {l.lap_number === fastest ? " · fastest" : l.is_valid ? "" : " (invalid)"}
        </option>
      ))}
    </select>
  );
}

function PresetChart({ sid, presetKey, lap, trace }: {
  sid: number; presetKey: PresetKey; lap: number | null; trace: SampleColumns | null;
}) {
  const preset: Preset = PRESETS[presetKey];
  // Sessions recorded before the trace existed still have speed in the samples.
  const fromSamples = preset.source === "samples" || (presetKey === "speed" && !trace?.total);
  const fields = preset.source === "samples" ? preset.series.map((s) => s.field) : ["own_car.speed_kph"];
  const samples = useApi<SampleColumns>(fromSamples ? samplesUrl(sid, fields, lap) : null);
  const bands = useMemo<Band[]>(() => (trace ? statusBands(trace.recorded_at, trace.fields.status ?? []) : []), [trace]);
  const chart = useMemo(() => {
    if (!fromSamples) return trace?.total ? { x: trace.recorded_at, series: seriesOf(preset, trace) } : null;
    if (!samples.data) return null;
    // Old sessions have no trace: speed falls back to the 2 Hz samples.
    const p = preset.source === "samples" ? preset : { ...preset, series: [{ ...preset.series[0], field: "own_car.speed_kph" }] };
    return { x: samples.data.recorded_at, series: seriesOf(p, samples.data) };
  }, [fromSamples, trace, samples.data, preset]);
  if (preset.source === "traces" && !fromSamples && trace && !trace.total) {
    return <p className="empty">This session was recorded before pedals and ERS were; newer sessions have them.</p>;
  }
  if (samples.error) return <p className="bad-text">{samples.error}</p>;
  if (!chart) return <p className="muted">Loading…</p>;
  return (
    <>
      <Chart x={chart.x} series={chart.series} time bands={bands} yRange={preset.yRange} />
      <BandLegend status={trace?.fields.status ?? []} />
    </>
  );
}

const COMPARE = [
  { field: "speed_kph", title: "Speed (km/h)", digits: 0 },
  { field: "throttle_pct", title: "Throttle (%)", digits: 0, range: [0, 100] as [number, number] },
  { field: "brake_pct", title: "Brake (%)", digits: 0, range: [0, 100] as [number, number] },
];

function CompareCharts({ lapA, lapB, a, b }: { lapA: number; lapB: number; a: SampleColumns; b: SampleColumns }) {
  const view = useMemo(() => {
    const overlay = overlayByDistance(a, b, [...COMPARE.map((c) => c.field), "status"]);
    const bands = [...statusBands(overlay.x, overlay.a.status, "top"), ...statusBands(overlay.x, overlay.b.status, "bottom")];
    const charts = COMPARE.map((c) => ({
      ...c,
      series: [
        { label: `Lap ${lapA}`, color: "var(--series-1)", values: overlay.a[c.field], digits: c.digits },
        { label: `Lap ${lapB}`, color: "var(--series-2)", values: overlay.b[c.field], digits: c.digits },
      ] satisfies ChartSeries[],
    }));
    return { x: overlay.x, bands, charts, status: [...(a.fields.status ?? []), ...(b.fields.status ?? [])] };
  }, [a, b, lapA, lapB]);
  return (
    <>
      {view.charts.map((c, i) => (
        <div key={c.field}>
          <h3 className="chart-title">{c.title}</h3>
          <Chart x={view.x} series={c.series} bands={view.bands} yRange={c.range} syncKey="compare"
                 height={i === 0 ? 220 : 140} xLabel={i === view.charts.length - 1 ? "Distance into the lap (m)" : undefined} />
        </div>
      ))}
      <BandLegend status={view.status} note={`Shading: top half lap ${lapA}, bottom half lap ${lapB}`} />
    </>
  );
}

function SpeedOnlyCompare({ sid, lapA, lapB }: { sid: number; lapA: number; lapB: number }) {
  const fields = ["own_car.speed_kph", "own_car.lap_distance_m"];
  const a = useApi<SampleColumns>(samplesUrl(sid, fields, lapA));
  const b = useApi<SampleColumns>(samplesUrl(sid, fields, lapB));
  const chart = useMemo(() => {
    if (!a.data || !b.data) return null;
    const o = overlayByDistance(a.data, b.data, ["own_car.speed_kph"]);
    return { x: o.x, series: [
      { label: `Lap ${lapA} (km/h)`, color: "var(--series-1)", values: o.a["own_car.speed_kph"], digits: 0 },
      { label: `Lap ${lapB} (km/h)`, color: "var(--series-2)", values: o.b["own_car.speed_kph"], digits: 0 },
    ] };
  }, [a.data, b.data, lapA, lapB]);
  if (!chart) return <p className="muted">Loading…</p>;
  return (
    <>
      <Chart x={chart.x} series={chart.series} xLabel="Distance into the lap (m)" />
      <p className="muted small">This session was recorded before the 10 Hz trace: speed only, about twice a second.</p>
    </>
  );
}

function LapCompare({ sid, laps, fastest }: { sid: number; laps: Lap[]; fastest: number | null }) {
  const timed = laps.filter((l) => l.lap_time_ms);
  const [lapA, setLapA] = useState<number | null>(fastest ?? timed[0]?.lap_number ?? null);
  const [lapB, setLapB] = useState<number | null>(timed.find((l) => l.lap_number !== (fastest ?? timed[0]?.lap_number))?.lap_number ?? null);
  const a = useApi<SampleColumns>(lapA === null ? null : tracesUrl(sid, lapA));
  const b = useApi<SampleColumns>(lapB === null ? null : tracesUrl(sid, lapB));
  if (timed.length < 2 || lapA === null || lapB === null) return null;
  const ready = a.data && b.data;
  return (
    <div>
      <h2>Compare laps</h2>
      <div className="chart-controls">
        <LapSelect laps={timed} value={lapA} fastest={fastest} onChange={(n) => n !== null && setLapA(n)} />
        vs
        <LapSelect laps={timed} value={lapB} fastest={fastest} onChange={(n) => n !== null && setLapB(n)} />
      </div>
      {!ready ? <p className="muted">Loading…</p>
        : a.data!.total && b.data!.total ? <CompareCharts lapA={lapA} lapB={lapB} a={a.data!} b={b.data!} />
        : <SpeedOnlyCompare sid={sid} lapA={lapA} lapB={lapB} />}
    </div>
  );
}

export function TelemetryTab({ sid, laps, fastest }: { sid: number; laps: Lap[]; fastest: number | null }) {
  const [preset, setPreset] = useState<PresetKey>("speed");
  const [lap, setLap] = useState<number | null>(null);
  const trace = useApi<SampleColumns>(tracesUrl(sid, lap));
  return (
    <>
      <div className="chart-controls">
        <span className="segmented">
          {Object.entries(PRESETS).map(([key, p]) => (
            <button key={key} className={preset === key ? "on" : ""} onClick={() => setPreset(key as PresetKey)}>{p.title}</button>
          ))}
        </span>
        <LapSelect laps={laps} value={lap} fastest={fastest} onChange={setLap} wholeSession />
      </div>
      {trace.data || trace.error
        ? <PresetChart sid={sid} presetKey={preset} lap={lap} trace={trace.data} />
        : <p className="muted">Loading…</p>}
      <LapCompare sid={sid} laps={laps} fastest={fastest} />
    </>
  );
}

