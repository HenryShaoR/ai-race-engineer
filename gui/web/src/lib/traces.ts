// The 10 Hz driving trace (racing/sampler/sinks/traces.py): status bits, the bands they shade
// on a chart, and two laps overlaid by distance into the lap.

import type { Band } from "../components/Chart";
import type { SampleColumns } from "./types";

/** Status bits, as the sampler writes them; listed in the order bands are drawn. */
export const STATUS_KINDS = [
  { bit: 2, label: "Pit lane", color: "var(--info)" },
  { bit: 8, label: "Safety car", color: "var(--bad)" },
  { bit: 4, label: "Yellow flag", color: "var(--warn)" },
  { bit: 1, label: "DRS open", color: "var(--good)" },
  { bit: 16, label: "Overtake / boost", color: "var(--series-4)" },
] as const;

/** Runs of consecutive points with ``bit`` set, as [first x, last x] intervals. A point without a
 *  status (another lap's point on a shared axis) neither starts nor ends a run. */
export function runs(x: (number | null)[], status: (number | null)[], bit: number): [number, number][] {
  const out: [number, number][] = [];
  let start: number | null = null;
  let last: number | null = null;
  x.forEach((xi, i) => {
    const s = status[i];
    if (xi === null || s === null || s === undefined) return;
    const on = (s & bit) !== 0;
    if (on && start === null) start = xi;
    if (!on && start !== null) {
      out.push([start, last ?? start]);
      start = null;
    }
    last = xi;
  });
  if (start !== null) out.push([start, last ?? start]);
  return out;
}

/** An x axis of distance: into the lap (one lap) or into the session (laps joined end to end).
 *  ``rows`` are the column indexes in axis order; rows without a distance are left out. */
export function distanceAxis(cols: SampleColumns, trackLengthM: number, wholeSession: boolean): { x: number[]; rows: number[] } {
  const dist = cols.fields.lap_distance_m ?? cols.fields["own_car.lap_distance_m"] ?? [];
  const laps = cols.lap.filter((l): l is number => l !== null);
  const firstLap = laps.length ? Math.min(...laps) : 0;
  const points: [number, number][] = [];
  dist.forEach((d, i) => {
    const lap = cols.lap[i];
    if (d === null || d < 0 || (wholeSession && (lap === null || lap === undefined))) return;
    points.push([wholeSession ? ((lap as number) - firstLap) * trackLengthM + d : d, i]);
  });
  points.sort((p, q) => p[0] - q[0]);
  return { x: points.map((p) => p[0]), rows: points.map((p) => p[1]) };
}

/** ``values`` in the order of ``rows``. */
export function pick<T>(values: T[] | undefined, rows: number[]): (T | null)[] {
  return rows.map((i) => values?.[i] ?? null);
}

/** Shaded bands for every status kind present; ``half`` puts one lap's bands in half the chart. */
export function statusBands(x: (number | null)[], status: (number | null)[], half?: Band["half"]): Band[] {
  return STATUS_KINDS.flatMap((kind) =>
    runs(x, status, kind.bit).map(([from, to]) => ({ from, to, color: kind.color, half })));
}

/** Which status kinds appear at all (for the legend). */
export function presentKinds(status: (number | null)[]): typeof STATUS_KINDS[number][] {
  const all = status.reduce<number>((acc, s) => acc | (s ?? 0), 0);
  return STATUS_KINDS.filter((k) => (all & k.bit) !== 0);
}

export interface LapOverlay {
  x: number[];
  a: Record<string, (number | null)[]>;
  b: Record<string, (number | null)[]>;
}

/** Two laps' values on one distance axis (metres, rounded), each null where it has no point. */
export function overlayByDistance(lapA: SampleColumns, lapB: SampleColumns, fields: string[]): LapOverlay {
  const index = (cols: SampleColumns) => {
    const map = new Map<number, number>();
    (cols.fields.lap_distance_m ?? cols.fields["own_car.lap_distance_m"] ?? []).forEach((d, i) => {
      if (d !== null && d >= 0) map.set(Math.round(d), i);
    });
    return map;
  };
  const ia = index(lapA);
  const ib = index(lapB);
  const x = [...new Set([...ia.keys(), ...ib.keys()])].sort((m, n) => m - n);
  const pick = (cols: SampleColumns, idx: Map<number, number>) => Object.fromEntries(fields.map((f) => [
    f, x.map((d) => { const i = idx.get(d); return i === undefined ? null : cols.fields[f]?.[i] ?? null; }),
  ]));
  return { x, a: pick(lapA, ia), b: pick(lapB, ib) };
}
