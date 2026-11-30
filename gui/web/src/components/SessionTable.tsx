import { useNavigate } from "react-router-dom";
import { dateTime, duration, label, lapTime } from "../lib/format";
import { useGameNames } from "../lib/games";
import type { SessionSummary } from "../lib/types";
import { Badge } from "./ui";

export function SessionTable({ items, liveId }: { items: SessionSummary[]; liveId?: number | null }) {
  const gameName = useGameNames();
  const navigate = useNavigate();
  return (
    <table className="table">
      <thead>
        <tr><th>Started</th><th>Game</th><th>Track</th><th>Type</th><th>Length</th><th>Laps</th><th>Best lap</th><th>Events</th><th>Radio</th></tr>
      </thead>
      <tbody>
        {items.map((s) => (
          <tr key={s.id} className="clickable" onClick={() => navigate(`/sessions/${s.id}`)}>
            <td>{dateTime(s.started_at)} {s.id === liveId ? <Badge tone="good">live</Badge> : null}</td>
            <td>{gameName(s.game_id)}</td>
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
  );
}
