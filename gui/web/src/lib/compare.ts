// Comparing two laps by distance into the lap: one curve per chart for each lap, built from the
// 10 Hz trace (speed, pedals, gear, ERS) or the 2 Hz samples (fuel, tyre wear, temperatures, pressures).

import { overlayByDistance } from "./traces";
import type { SampleColumns } from "./types";

export interface CompareSpec {
  title: string;
  /** Averaged when there are several (e.g. the four tyres). */
  fields: string[];
  digits?: number;
  range?: [number, number];
  /** Plot the change since the lap began: "used" counts down (fuel), "gained" counts up (wear). */
  fromLapStart?: "used" | "gained";
  map?: (v: number) => number;
  stepped?: boolean;
}

/** One lap's values for a chart: the fields averaged, mapped, and made relative to the lap start. */
export function curve(cols: SampleColumns, spec: CompareSpec): (number | null)[] {
  const n = cols.recorded_at.length;
  const values = Array.from({ length: n }, (_, i) => {
    const vals = spec.fields.map((f) => cols.fields[f]?.[i]).filter((v): v is number => typeof v === "number");
    if (!vals.length) return null;
    const avg = vals.reduce((a, b) => a + b, 0) / vals.length;
    return spec.map ? spec.map(avg) : avg;
  });
  if (!spec.fromLapStart) return values;
  const start = values.find((v) => v !== null);
  if (start === undefined || start === null) return values;
  return values.map((v) => (v === null ? null : spec.fromLapStart === "used" ? start - v : v - start));
}

export interface LapComparison {
  x: number[];
  charts: { spec: CompareSpec; a: (number | null)[]; b: (number | null)[] }[];
  statusA: (number | null)[];
  statusB: (number | null)[];
}

function derived(cols: SampleColumns, specs: CompareSpec[]): SampleColumns {
  const fields: Record<string, (number | null)[]> = {
    lap_distance_m: cols.fields.lap_distance_m ?? cols.fields["own_car.lap_distance_m"] ?? [],
    status: cols.fields.status ?? [],
  };
  specs.forEach((spec, i) => { fields[`c${i}`] = curve(cols, spec); });
  return { ...cols, fields };
}

export function compareLaps(a: SampleColumns, b: SampleColumns, specs: CompareSpec[]): LapComparison {
  const keys = [...specs.map((_, i) => `c${i}`), "status"];
  const o = overlayByDistance(derived(a, specs), derived(b, specs), keys);
  return {
    x: o.x,
    charts: specs.map((spec, i) => ({ spec, a: o.a[`c${i}`], b: o.b[`c${i}`] })),
    statusA: o.a.status,
    statusB: o.b.status,
  };
}
