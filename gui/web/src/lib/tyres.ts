// The tyres card's compound labels.

import type { TyresDomain } from "./types";

export const CORNER_KEYS = ["fl", "fr", "rl", "rr"] as const;
export type CornerKey = (typeof CORNER_KEYS)[number];

/** Each corner's compound when the set is mixed (the corners report different ones), else null:
 *  one compound for the car is then shown for the whole set. Unknown corners are ignored. */
export function mixedCompounds(tyres: TyresDomain | null | undefined): Record<CornerKey, string | null> | null {
  if (!tyres) return null;
  const each = Object.fromEntries(CORNER_KEYS.map((c) => [c, tyres[c]?.compound ?? null])) as Record<CornerKey, string | null>;
  const known = new Set(Object.values(each).filter(Boolean));
  return known.size > 1 ? each : null;
}
