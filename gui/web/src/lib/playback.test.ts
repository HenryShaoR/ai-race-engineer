import { elapsed, type Frame, frameIndexAt, stateAt } from "./playback";
import type { ConversationTurn, RaceEvent, SessionDomain, SessionRow } from "./types";

const frames = [10, 10.5, 11, 12].map((t, i): Frame => ({ t, domains: { own_car: { speed_kph: 100 + i } as never } }));
const session: SessionRow = { id: 3, session_uid: "u", game_id: "f1_25", track: "Monza", session_type: "race", started_at: 9, ended_at: 20 };
const event = (id: number, at: number): RaceEvent => ({
  id, session_id: 3, type: "lap_completed", priority: 1, lap: 1, created_at: at, valid_until: null, payload: {}, critical: false,
});

describe("playback", () => {
  it("finds the frame at or before a time", () => {
    expect(frameIndexAt(frames, 9)).toBe(-1);
    expect(frameIndexAt(frames, 10)).toBe(0);
    expect(frameIndexAt(frames, 11.9)).toBe(2);
    expect(frameIndexAt(frames, 99)).toBe(3);
    expect(frameIndexAt([], 5)).toBe(-1);
  });

  it("builds the dashboard's state at a moment: that frame, and only the past events and radio", () => {
    const turn = { id: 1, created_at: 11.5 } as ConversationTurn;
    const state = stateAt(session, frames, [event(1, 10.2), event(2, 11.6)], [turn], 11.2);
    expect(state.domains?.own_car?.speed_kph).toBe(102);
    expect(state.updatedAt?.own_car).toBe(11);
    expect(state.events?.map((e) => e.id)).toEqual([1]);
    expect(state.turns).toEqual([]);
    expect(state.session?.id).toBe(3);
    expect(stateAt(session, frames, [], [], 5).domains).toEqual({}); // before the first sample
  });

  it("falls back to the session's stored session domain for samples recorded without one", () => {
    const state = { track_length_m: 5891, total_laps: 13 } as SessionDomain;
    expect(stateAt({ ...session, state }, frames, [], [], 11).domains?.session).toBe(state);
    const own = { ...frames[0], domains: { ...frames[0].domains, session: { track_length_m: 5000 } as SessionDomain } };
    expect(stateAt({ ...session, state }, [own], [], [], 10).domains?.session?.track_length_m).toBe(5000); // the sample's own
    expect(stateAt({ ...session, state }, frames, [], [], 5).domains).toEqual({}); // still nothing before the first sample
  });

  it("formats elapsed time", () => {
    expect(elapsed(0)).toBe("0:00");
    expect(elapsed(75.9)).toBe("1:15");
    expect(elapsed(3725)).toBe("1:02:05");
  });
});
