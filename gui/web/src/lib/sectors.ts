// Sector times for the live lap card: the current lap's three (the one being driven counts up)
// and the last completed lap's three.

import type { Lap, OwnCarDomain, StandingsDomain } from "./types";

export interface SectorTime {
  ms: number | null;
  /** The sector being driven now (its time is still counting). */
  running: boolean;
}

/** The current lap's sectors: finished ones fixed, the current one counting up from the lap time. */
export function liveSectors(car: OwnCarDomain | undefined): SectorTime[] {
  const sector = car?.sector ?? null;
  const now = car?.current_lap_time_ms ?? null;
  const s1 = sector !== null && sector > 1 ? car?.sector1_time_ms ?? null : null;
  const s2 = sector !== null && sector > 2 ? car?.sector2_time_ms ?? null : null;
  const minus = (...parts: (number | null)[]) =>
    now === null || parts.some((p) => p === null) ? null : Math.max(0, now - parts.reduce<number>((a, p) => a + (p as number), 0));
  return [
    { ms: sector === 1 ? now : s1, running: sector === 1 },
    { ms: sector === 2 ? minus(car?.sector1_time_ms ?? null) : s2, running: sector === 2 },
    { ms: sector === 3 ? minus(car?.sector1_time_ms ?? null, car?.sector2_time_ms ?? null) : null, running: sector === 3 },
  ];
}

/** The best time in each sector over valid laps (null where no lap has one). */
export function bestSectors(laps: Lap[]): (number | null)[] {
  return [0, 1, 2].map((i) => {
    const times = laps.filter((l) => l.is_valid).map((l) => lapSectors(l)[i]).filter((ms): ms is number => ms !== null);
    return times.length ? Math.min(...times) : null;
  });
}

/** Which sectors are personal bests: a finished time that matches or beats the best of the earlier
 *  laps (the first timed sector of a session is one). Nothing on an invalid lap. */
export function personalBests(times: (number | null)[], earlierBest: (number | null)[], valid: boolean): boolean[] {
  return times.map((ms, i) => valid && ms !== null && (earlierBest[i] === null || ms <= (earlierBest[i] as number)));
}

/** Purple allows this much: the game's history and the sampler's lap record can round a sector
 *  differently (21.637 against 21.638 for the same sector). */
export const SESSION_BEST_SLACK_MS = 2;

/** The fastest time in each sector by any car this session (null where no game reports them). */
export function sessionBestSectors(standings: StandingsDomain | null | undefined): (number | null)[] {
  return [0, 1, 2].map((i) => {
    const times = (standings?.entries ?? []).map((e) => e.best_sectors_ms?.[i]).filter((ms): ms is number => !!ms);
    return times.length ? Math.min(...times) : null;
  });
}

export type SectorMark = "sb" | "pb" | null;

/** Purple ("sb") for the session's fastest sector by anyone, else green ("pb") for a personal
 *  best; nothing on an invalid lap. ``later`` holds a later lap's finished sectors (the lap being
 *  driven, when it is valid): a sector it has beaten is no longer either. */
export function sectorMarks(times: (number | null)[], earlierBest: (number | null)[], sessionBest: (number | null)[],
                            valid: boolean, later: (number | null)[] = [null, null, null]): SectorMark[] {
  const pb = personalBests(times, earlierBest, valid);
  return times.map((ms, i) => {
    if (!valid || ms === null) return null;
    const since = later[i];
    if (since !== null && since !== undefined && since < ms) return null;
    const best = sessionBest[i];
    if (best !== null && ms <= best + SESSION_BEST_SLACK_MS) return "sb";
    return pb[i] ? "pb" : null;
  });
}

/** A completed lap's three sector times. */
export function lapSectors(lap: Lap | undefined): (number | null)[] {
  return lap ? [lap.sector1_ms, lap.sector2_ms, lap.sector3_ms] : [null, null, null];
}
