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

/** Runs of consecutive points with ``bit`` set, as [first x, last x] intervals. */
export function runs(x: (number | null)[], status: (number | null)[], bit: number): [number, number][] {
  const out: [number, number][] = [];
  let start: number | null = null;
  let last: number | null = null;
  x.forEach((xi, i) => {
    const on = xi !== null && ((status[i] ?? 0) & bit) !== 0;
    if (on && start === null) start = xi;
    if (!on && start !== null) {
      out.push([start, last ?? start]);
      start = null;
    }
    if (xi !== null) last = xi;
  });
  if (start !== null) out.push([start, last ?? start]);
  return out;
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
