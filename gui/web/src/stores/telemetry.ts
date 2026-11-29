// Rolling telemetry history for the live charts, filled straight from the live store
// (outside React, so a 20 Hz stream costs no renders). Times are server timestamps.

import { Ring } from "../lib/ring";
import { useLive } from "./live";

export const HISTORY_S = 60;
// 60 s at 20 Hz, with headroom.
export const speedRpm = new Ring(1600, 2);

let lastSession: number | null = null;

useLive.subscribe((state, prev) => {
  const sid = state.session?.id ?? null;
  if (sid !== lastSession) {
    lastSession = sid;
    speedRpm.clear();
  }
  const car = state.domains.own_car;
  const at = state.updatedAt.own_car;
  if (car && at !== undefined && (car !== prev.domains.own_car || at !== prev.updatedAt.own_car)) {
    speedRpm.push(at, car.speed_kph, car.rpm);
  }
});
