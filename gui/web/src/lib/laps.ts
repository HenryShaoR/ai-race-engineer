// Lap analysis for a session: bests, deltas, fuel per lap and stints (pure, for the Laps tab).

import type { Lap } from "./types";

export interface LapRow extends Lap {
  /** Time lost to the session's best valid lap, ms (null for an invalid or untimed lap). */
  delta_ms: number | null;
  fuel_used_kg: number | null;
  best: boolean;
  stint: number;
}

export interface LapAnalysis {
  rows: LapRow[];
  bestLapMs: number | null;
  /** Best valid time per sector (index 0-2). */
  bestSectors: (number | null)[];
  stints: { stint: number; compound: string | null; laps: number }[];
}

const timed = (ms: number | null | undefined): ms is number => typeof ms === "number" && ms > 0;

function minOf(values: (number | null)[]): number | null {
  const ok = values.filter(timed);
  return ok.length ? Math.min(...ok) : null;
}

export function analyseLaps(laps: Lap[]): LapAnalysis {
  const valid = laps.filter((l) => l.is_valid);
  const bestLapMs = minOf(valid.map((l) => l.lap_time_ms));
  const bestSectors = (["sector1_ms", "sector2_ms", "sector3_ms"] as const).map((k) => minOf(valid.map((l) => l[k])));
  const stints: LapAnalysis["stints"] = [];
  const rows = laps.map((lap, i) => {
    // A new stint starts when the compound changes (a pit stop for tyres).
    if (i === 0 || (lap.compound ?? null) !== (laps[i - 1].compound ?? null)) {
      stints.push({ stint: stints.length + 1, compound: lap.compound, laps: 0 });
    }
    stints[stints.length - 1].laps += 1;
    const used = lap.fuel_start_kg !== null && lap.fuel_end_kg !== null ? lap.fuel_start_kg - lap.fuel_end_kg : null;
    return {
      ...lap,
      delta_ms: lap.is_valid && timed(lap.lap_time_ms) && bestLapMs !== null ? lap.lap_time_ms - bestLapMs : null,
      // A refuel makes the difference negative: not fuel used on that lap.
      fuel_used_kg: used !== null && used >= 0 ? used : null,
      best: lap.is_valid && bestLapMs !== null && lap.lap_time_ms === bestLapMs,
      stint: stints.length,
    };
  });
  return { rows, bestLapMs, bestSectors, stints };
}

/** Average of the valid, timed laps, ignoring outliers more than 107 % of the best (in/out laps, incidents). */
export function racePaceMs(rows: LapRow[]): number | null {
  const best = minOf(rows.filter((r) => r.is_valid).map((r) => r.lap_time_ms));
  if (best === null) return null;
  const clean = rows.filter((r) => r.is_valid && timed(r.lap_time_ms) && r.lap_time_ms <= best * 1.07)
    .map((r) => r.lap_time_ms as number);
  return clean.length ? clean.reduce((a, b) => a + b, 0) / clean.length : null;
}
