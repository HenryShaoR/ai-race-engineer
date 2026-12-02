// Past sessions in the current database (live race history, or the replay database).

import { useCallback, useEffect, useState } from "react";
import { ImportRecording } from "../components/ImportRecording";
import { SessionTable } from "../components/SessionTable";
import { Card, Empty, PageHeader } from "../components/ui";
import { api } from "../lib/api";
import type { SessionSummary, Status } from "../lib/types";
import { useIsHost, useLive } from "../stores/live";

const PAGE = 25;

export function Sessions() {
  const isHost = useIsHost();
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
      <PageHeader title="Sessions"
                  subtitle={profile === "replay" ? "Sessions replayed from recordings, kept apart from your race history." : "Every session the sampler has recorded."}
                  actions={isHost ? (
                    <span className="segmented">
                      <button className={profile === "live" ? "on" : ""} onClick={() => switchProfile("live")}>Race history</button>
                      <button className={profile === "replay" ? "on" : ""} onClick={() => switchProfile("replay")}>Replays</button>
                    </span>
                  ) : undefined} />
      <Card title={total ? `${total} session${total === 1 ? "" : "s"}` : "Sessions"}>
        {isHost && profile === "replay" ? <ImportRecording onImported={load} /> : null}
        {error ? <p className="bad-text">{error}</p> : null}
        {items.length === 0 ? <Empty>No sessions in this database yet.</Empty> : (
          <SessionTable items={items} liveId={items.find((s) => s.id === activeId && !s.ended_at)?.id} />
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
