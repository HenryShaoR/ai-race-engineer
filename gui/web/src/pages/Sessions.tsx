// Past sessions in the current database (live race history, or the replay database).

import { useCallback, useEffect, useState } from "react";
import { Badge, Card, Empty } from "../components/ui";
import { api } from "../lib/api";
import { dateTime, duration, label, lapTime } from "../lib/format";
import type { SessionSummary, Status } from "../lib/types";
import { useLive } from "../stores/live";

const PAGE = 25;

export function Sessions() {
  const profile = useLive((s) => s.dbProfile);
  const activeId = useLive((s) => s.session?.id);
  const [items, setItems] = useState<SessionSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    api.get<{ items: SessionSummary[]; total: number }>(`/api/sessions?limit=${PAGE}&offset=${offset}`)
      .then((r) => { setItems(r.items); setTotal(r.total); setError(null); })
      .catch((err) => setError(String(err.message ?? err)));
  }, [offset]);

  useEffect(load, [load, profile, activeId]);

  const switchProfile = async (next: "live" | "replay") => {
    try {
      const status = await api.post<Status>("/api/db/profile", { profile: next });
      useLive.setState({ dbProfile: status.db_profile });
      setOffset(0);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <div className="page">
      <Card title="Sessions" extra={(
        <span className="segmented">
          <button className={profile === "live" ? "on" : ""} onClick={() => switchProfile("live")}>Race history</button>
          <button className={profile === "replay" ? "on" : ""} onClick={() => switchProfile("replay")}>Replays</button>
        </span>
      )}>
        {error ? <p className="bad-text">{error}</p> : null}
        {items.length === 0 ? <Empty>No sessions in this database yet.</Empty> : (
          <table className="table">
            <thead>
              <tr><th>Started</th><th>Game</th><th>Track</th><th>Type</th><th>Length</th><th>Laps</th><th>Best lap</th><th>Events</th><th>Radio</th></tr>
            </thead>
            <tbody>
              {items.map((s) => (
                <tr key={s.id}>
                  <td>{dateTime(s.started_at)} {s.id === activeId && !s.ended_at ? <Badge tone="good">live</Badge> : null}</td>
                  <td>{s.game_id}</td>
                  <td>{s.track ?? "–"}</td>
                  <td>{label(s.session_type)}</td>
                  <td>{duration(s.ended_at ? s.ended_at - s.started_at : null)}</td>
                  <td>{s.lap_count}</td>
                  <td>{lapTime(s.best_lap_ms)}</td>
                  <td>{s.event_count}</td>
                  <td>{s.turn_count}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {total > PAGE ? (
          <div className="pager">
            <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>Newer</button>
            <span className="muted">{offset + 1}–{Math.min(total, offset + PAGE)} of {total}</span>
            <button disabled={offset + PAGE >= total} onClick={() => setOffset(offset + PAGE)}>Older</button>
          </div>
        ) : null}
      </Card>
    </div>
  );
}
