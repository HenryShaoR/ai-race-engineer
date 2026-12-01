// Playing back a past session: its stored samples (2 a second, every domain) become the dashboard's
// state at any moment, with the events and radio up to that moment.

import type { LiveState } from "../stores/live";
import { MAX_EVENTS, MAX_TURNS } from "../stores/live";
import type { ConversationTurn, DomainName, Domains, RaceEvent, SessionDomain, SessionRow } from "./types";

export interface Frame {
  t: number;
  domains: Domains;
}

/** Index of the last frame at or before ``t`` (-1 when ``t`` is before the first). */
export function frameIndexAt(frames: Frame[], t: number): number {
  let lo = 0;
  let hi = frames.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (frames[mid].t <= t) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

function upTo<T extends { created_at: number }>(items: T[], t: number, max: number): T[] {
  const shown = items.filter((item) => item.created_at <= t);
  return shown.length > max ? shown.slice(shown.length - max) : shown;
}

/** The dashboard's state at ``t``: the frame then, and the events and radio so far.
 *  Samples recorded before they kept the session domain fall back to the session's stored one
 *  (track, its length, the laps: what the map and the banner need, and they do not change). */
export function stateAt(session: SessionRow & { state?: SessionDomain | null }, frames: Frame[], events: RaceEvent[],
                        turns: ConversationTurn[], t: number): Partial<LiveState> {
  const frame = frames[frameIndexAt(frames, t)];
  const recorded: Domains = frame ? frame.domains : {};
  const domains: Domains = !frame || recorded.session || !session.state ? recorded : { ...recorded, session: session.state };
  const updatedAt: Partial<Record<DomainName, number>> = {};
  for (const name of Object.keys(domains) as DomainName[]) updatedAt[name] = frame.t;
  return {
    connected: true,
    session,
    heartbeat: { status: "running", game_id: session.game_id, updated_at: t },
    domains,
    updatedAt,
    events: upTo(events, t, MAX_EVENTS),
    turns: upTo(turns, t, MAX_TURNS),
  };
}

/** "m:ss" (or "h:mm:ss") of a span of seconds. */
export function elapsed(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}
