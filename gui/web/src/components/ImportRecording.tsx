// Import a recording into the replay database (as fast as possible, dated when it was recorded),
// so it can be browsed like any session without replaying it in real time.

import { useEffect, useState } from "react";
import { api, ApiError } from "../lib/api";
import { bytes } from "../lib/format";
import type { Recording } from "../lib/types";

export interface ImportInfo {
  state: "idle" | "running" | "done" | "failed";
  recording: string | null;
  error: string | null;
  finished_at: number | null;
}

const POLL_MS = 1000;

export function ImportRecording({ onImported }: { onImported: () => void }) {
  const [recordings, setRecordings] = useState<Recording[]>([]);
  const [choice, setChoice] = useState("");
  const [info, setInfo] = useState<ImportInfo | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.get<{ items: Recording[] }>("/api/recordings").then((r) => {
      setRecordings(r.items);
      setChoice((current) => current || r.items[0]?.path || "");
    }).catch((err) => setError(String(err.message ?? err)));
    api.get<ImportInfo>("/api/recordings/import").then(setInfo).catch(() => undefined);
  }, []);

  const running = info?.state === "running";
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => {
      api.get<ImportInfo>("/api/recordings/import").then((next) => {
        setInfo(next);
        if (next.state === "done") onImported();
      }).catch(() => undefined);
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [running, onImported]);

  const start = async () => {
    setError(null);
    try {
      setInfo(await api.post<ImportInfo>("/api/recordings/import", { replay_path: choice }));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    }
  };

  return (
    <div className="import-row">
      <div className="field-row">
        <select value={choice} onChange={(e) => setChoice(e.target.value)} disabled={!recordings.length || running}
                aria-label="Recording to import">
          {recordings.length === 0 ? <option>No .rec files found</option> : null}
          {recordings.map((r) => <option key={r.path} value={r.path}>{r.name} ({bytes(r.size)})</option>)}
        </select>
        <button type="button" disabled={!choice || running} onClick={() => void start()}>
          {running ? "Importing…" : "Import recording"}
        </button>
        {info?.state === "done" ? <span className="muted small">Imported {info.recording}.</span> : null}
      </div>
      {info?.state === "failed" ? <p className="error">Importing {info.recording} failed: {info.error}</p> : null}
      {error ? <p className="error">{error}</p> : null}
    </div>
  );
}
