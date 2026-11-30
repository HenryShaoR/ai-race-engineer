// A past session's telemetry. The preset buttons pick what is shown, both over the session (or
// one lap) and, for values that repeat every lap, as two laps compared by distance into the lap.
// Charts are shaded where DRS, the pit lane, a yellow flag or the safety car affected the lap.
// Speed, pedals, gear and ERS come from the 10 Hz trace; the rest from the 2 Hz samples.

import { useMemo, useState } from "react";
import { useApi } from "../lib/api";
import { type CompareSpec, compareLaps } from "../lib/compare";
import { lapTime } from "../lib/format";
import { distanceAxis, overlayByDistance, pick, presentKinds, statusBands } from "../lib/traces";
import type { Lap, SampleColumns } from "../lib/types";
import { Chart, type Band, type ChartSeries } from "./Chart";

const CORNERS = [["fl", "FL", "var(--series-1)"], ["fr", "FR", "var(--series-2)"],
                 ["rl", "RL", "var(--series-3)"], ["rr", "RR", "var(--series-4)"]] as const;
const WEAR_FIELDS = CORNERS.map(([c]) => `tyres.${c}.wear_pct`);
const toMJ = (j: number) => j / 1e6;

interface PresetSeries {
  field: string;
  label: string;
  color: string;
  digits?: number;
  scale?: string;
  /** Applied to each value (e.g. J -> MJ). */
  map?: (v: number) => number;
  stepped?: boolean;
}

interface Preset {
  title: string;
  /** "traces": the 10 Hz trace; "samples": the 2 Hz domain snapshots. */
  source: "traces" | "samples";
  series: PresetSeries[];
  yRange?: [number, number];
  /** Charts for comparing two laps; absent when the value does not repeat lap to lap. */
  compare?: CompareSpec[];
}

const corners = (key: string, digits = 1): PresetSeries[] =>
  CORNERS.map(([c, name, color]) => ({ field: `tyres.${c}.${key}`, label: name, color, digits }));

/** One compare chart per corner: averaging the four would hide the differences between them. */
const cornerCompare = (key: string, unit: string, digits: number): CompareSpec[] =>
  CORNERS.map(([c, name]) => ({ title: `${name} (${unit})`, fields: [`tyres.${c}.${key}`], digits }));

export const PRESETS = {
  speed: {
    title: "Speed", source: "traces",
    series: [{ field: "speed_kph", label: "Speed (km/h)", color: "var(--series-1)", digits: 0 }],
    compare: [{ title: "Speed (km/h)", fields: ["speed_kph"], digits: 0 }],
  },
  pedals: {
    title: "Pedals", source: "traces", yRange: [0, 100],
    series: [
      { field: "throttle_pct", label: "Throttle (%)", color: "var(--series-3)", digits: 0 },
      { field: "brake_pct", label: "Brake (%)", color: "var(--bad)", digits: 0 },
    ],
    compare: [
      { title: "Throttle (%)", fields: ["throttle_pct"], digits: 0, range: [0, 100] },
      { title: "Brake (%)", fields: ["brake_pct"], digits: 0, range: [0, 100] },
    ],
  },
  steering: {
    title: "Steering", source: "traces", yRange: [-100, 100],
    series: [{ field: "steer_pct", label: "Steering (% left − / right +)", color: "var(--series-2)", digits: 0 }],
    compare: [{ title: "Steering (%, left − / right +)", fields: ["steer_pct"], digits: 0, range: [-100, 100] }],
  },
  gear: {
    title: "Gear", source: "traces",
    series: [{ field: "gear", label: "Gear", color: "var(--series-1)", digits: 0, stepped: true }],
    compare: [{ title: "Gear", fields: ["gear"], digits: 0, stepped: true }],
  },
  ers: {
    title: "ERS", source: "traces",
    series: [
      { field: "ers_store_pct", label: "Battery (%)", color: "var(--series-1)", digits: 0 },
      { field: "ers_deployed_j", label: "Deployed this lap (MJ)", color: "var(--series-2)", digits: 2, scale: "mj", map: toMJ },
    ],
    compare: [
      { title: "Battery (%)", fields: ["ers_store_pct"], digits: 0, range: [0, 100] },
      { title: "Deployed this lap (MJ)", fields: ["ers_deployed_j"], digits: 2, map: toMJ },
    ],
  },
  fuel: {
    title: "Fuel", source: "samples",
    series: [{ field: "fuel.fuel_in_tank_kg", label: "Fuel (kg)", color: "var(--series-2)", digits: 2 }],
    compare: [{ title: "Fuel used since the lap started (kg)", fields: ["fuel.fuel_in_tank_kg"], digits: 2, fromLapStart: "used" }],
  },
  wear: {
    title: "Tyre wear", source: "samples", series: corners("wear_pct"),
    compare: [{ title: "Tyre wear added this lap, average of the four (%)", fields: WEAR_FIELDS, digits: 2, fromLapStart: "gained" }],
  },
  temps: {
    title: "Tyre temperature", source: "samples", series: corners("surface_temp_c", 0),
    compare: cornerCompare("surface_temp_c", "°C", 0),
  },
  pressures: {
    title: "Tyre pressure", source: "samples", series: corners("pressure_psi", 2),
    compare: cornerCompare("pressure_psi", "psi", 2),
  },
  brakes: {
    title: "Brake temperature", source: "samples", series: corners("brake_temp_c", 0),
    compare: cornerCompare("brake_temp_c", "°C", 0),
  },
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

function seriesOf(preset: Preset, cols: SampleColumns, rows?: number[]): ChartSeries[] {
  return preset.series.map((s) => {
    const raw = cols.fields[s.field] ?? [];
    const ordered = rows ? pick(raw, rows) : raw;
    return {
      label: s.label, color: s.color, digits: s.digits, scale: s.scale, stepped: s.stepped,
      values: ordered.map((v) => (v === null ? null : s.map ? s.map(v) : v)),
    };
  });
}

/** The chart's x axis: distance (into the lap, or in km into the session) when the track length is
 *  known, else time. ``rows`` orders the columns along it. */
function xAxis(cols: SampleColumns, trackLengthM: number | null, lap: number | null) {
  if (!trackLengthM) return { x: cols.recorded_at, rows: undefined, time: true, label: undefined };
  const axis = distanceAxis(cols, trackLengthM, lap === null);
  return lap === null
    ? { x: axis.x.map((m) => m / 1000), rows: axis.rows, time: false, label: "Distance into the session (km)" }
    : { x: axis.x, rows: axis.rows, time: false, label: "Distance into the lap (m)" };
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

function PresetChart({ sid, presetKey, lap, trace, trackLengthM }: {
  sid: number; presetKey: PresetKey; lap: number | null; trace: SampleColumns | null; trackLengthM: number | null;
}) {
  const preset: Preset = PRESETS[presetKey];
  // Sessions recorded before the trace existed still have speed in the samples.
  const fromSamples = preset.source === "samples" || (presetKey === "speed" && !trace?.total);
  const fields = [...(preset.source === "samples" ? preset.series.map((s) => s.field) : ["own_car.speed_kph"]),
                  "own_car.lap_distance_m"];
  const samples = useApi<SampleColumns>(fromSamples ? samplesUrl(sid, fields, lap) : null);
  const bands = useMemo<Band[]>(() => {
    if (!trace) return [];
    const axis = xAxis(trace, trackLengthM, lap);
    return statusBands(axis.x, axis.rows ? pick(trace.fields.status, axis.rows) : trace.fields.status ?? []);
  }, [trace, trackLengthM, lap]);
  const chart = useMemo(() => {
    const cols = fromSamples ? samples.data : trace?.total ? trace : null;
    if (!cols) return null;
    const p = fromSamples && preset.source !== "samples"
      ? { ...preset, series: [{ ...preset.series[0], field: "own_car.speed_kph" }] } : preset;
    const axis = xAxis(cols, trackLengthM, lap);
    return { ...axis, series: seriesOf(p, cols, axis.rows) };
  }, [fromSamples, trace, samples.data, preset, trackLengthM, lap]);
  if (preset.source === "traces" && !fromSamples && trace && !trace.total) {
    return <p className="empty">This session was recorded before pedals, gear and ERS were; newer sessions have them.</p>;
  }
  if (samples.error) return <p className="bad-text">{samples.error}</p>;
  if (!chart) return <p className="muted">Loading…</p>;
  return (
    <>
      <Chart x={chart.x} series={chart.series} time={chart.time} xLabel={chart.label} bands={bands} yRange={preset.yRange} />
      <BandLegend status={trace?.fields.status ?? []} />
    </>
  );
}

function CompareCharts({ specs, lapA, lapB, a, b }: {
  specs: CompareSpec[]; lapA: number; lapB: number; a: SampleColumns; b: SampleColumns;
}) {
  const view = useMemo(() => {
    const cmp = compareLaps(a, b, specs);
    const bands = [...statusBands(cmp.x, cmp.statusA, "top"), ...statusBands(cmp.x, cmp.statusB, "bottom")];
    const charts = cmp.charts.map(({ spec, a: ya, b: yb }) => ({
      spec,
      series: [
        { label: `Lap ${lapA}`, color: "var(--series-1)", values: ya, digits: spec.digits, stepped: spec.stepped },
        { label: `Lap ${lapB}`, color: "var(--series-2)", values: yb, digits: spec.digits, stepped: spec.stepped },
      ] satisfies ChartSeries[],
    }));
    return { x: cmp.x, bands, charts, status: [...cmp.statusA, ...cmp.statusB] };
  }, [a, b, specs, lapA, lapB]);
  const shaded = view.bands.length > 0;
  return (
    <>
      {view.charts.map((c, i) => (
        <div key={c.spec.title}>
          <h3 className="chart-title">{c.spec.title}</h3>
          <Chart x={view.x} series={c.series} bands={view.bands} yRange={c.spec.range} syncKey="compare"
                 height={view.charts.length > 1 ? 160 : 220}
                 xLabel={i === view.charts.length - 1 ? "Distance into the lap (m)" : undefined} />
        </div>
      ))}
      <BandLegend status={view.status} note={shaded ? `Shading: top half lap ${lapA}, bottom half lap ${lapB}` : undefined} />
    </>
  );
}

/** Sessions recorded before the 10 Hz trace: speed from the samples only. */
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

function lapUrl(sid: number, preset: Preset, lap: number | null): string | null {
  if (lap === null || !preset.compare) return null;
  if (preset.source === "traces") return tracesUrl(sid, lap);
  const fields = [...new Set([...preset.compare.flatMap((c) => c.fields), "own_car.lap_distance_m"])];
  return samplesUrl(sid, fields, lap);
}

function LapCompare({ sid, laps, fastest, presetKey }: { sid: number; laps: Lap[]; fastest: number | null; presetKey: PresetKey }) {
  const preset: Preset = PRESETS[presetKey];
  const timed = laps.filter((l) => l.lap_time_ms);
  const first = fastest ?? timed[0]?.lap_number ?? null;
  const [lapA, setLapA] = useState<number | null>(first);
  const [lapB, setLapB] = useState<number | null>(timed.find((l) => l.lap_number !== first)?.lap_number ?? null);
  const a = useApi<SampleColumns>(lapUrl(sid, preset, lapA));
  const b = useApi<SampleColumns>(lapUrl(sid, preset, lapB));
  if (timed.length < 2 || lapA === null || lapB === null) return null;
  const body = () => {
    if (!preset.compare) {
      return <p className="muted">{preset.title} doesn't repeat lap to lap: pick another chart to compare laps.</p>;
    }
    if (!a.data || !b.data) return <p className="muted">{a.error ?? b.error ?? "Loading…"}</p>;
    if (preset.source === "traces" && (!a.data.total || !b.data.total)) {
      return presetKey === "speed" ? <SpeedOnlyCompare sid={sid} lapA={lapA} lapB={lapB} />
        : <p className="muted">This session was recorded before pedals, gear and ERS were; newer sessions have them.</p>;
    }
    return <CompareCharts specs={preset.compare} lapA={lapA} lapB={lapB} a={a.data} b={b.data} />;
  };
  return (
    <div>
      <h2>Compare laps · {preset.title}</h2>
      <div className="chart-controls">
        <LapSelect laps={timed} value={lapA} fastest={fastest} onChange={(n) => n !== null && setLapA(n)} />
        vs
        <LapSelect laps={timed} value={lapB} fastest={fastest} onChange={(n) => n !== null && setLapB(n)} />
      </div>
      {body()}
    </div>
  );
}

export function TelemetryTab({ sid, laps, fastest, trackLengthM }: {
  sid: number; laps: Lap[]; fastest: number | null; trackLengthM: number | null;
}) {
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
        ? <PresetChart sid={sid} presetKey={preset} lap={lap} trace={trace.data} trackLengthM={trackLengthM} />
        : <p className="muted">Loading…</p>}
      <LapCompare sid={sid} laps={laps} fastest={fastest} presetKey={preset} />
    </>
  );
}
