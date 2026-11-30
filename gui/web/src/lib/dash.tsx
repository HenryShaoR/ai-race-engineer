// Where the dashboard's cards read from: the live stream (default), or a past session being
// played back. Both are LiveState stores, so the cards are the same either way.

import { createContext, useContext } from "react";
import { type LiveState, useLive } from "../stores/live";
import { speedRpm } from "../stores/telemetry";
import type { Ring } from "./ring";

export type StoreHook = <T>(selector: (s: LiveState) => T) => T;

export interface DashSource {
  useStore: StoreHook;
  /** Speed and RPM history for the car card's chart. */
  ring: Ring;
  mode: "live" | "playback";
}

export const DashContext = createContext<DashSource>({ useStore: useLive, ring: speedRpm, mode: "live" });

export function useDashSource(): DashSource {
  return useContext(DashContext);
}

/** Read a slice of the dashboard's state (live or playback). */
export function useDash<T>(selector: (s: LiveState) => T): T {
  return useContext(DashContext).useStore(selector);
}
