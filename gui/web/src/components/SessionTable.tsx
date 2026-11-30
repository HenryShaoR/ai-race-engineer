import { useNavigate } from "react-router-dom";
import { dateTime, duration, label, lapTime } from "../lib/format";
import { useGameNames } from "../lib/games";
import type { SessionSummary } from "../lib/types";
import { ChevronIcon } from "./icons";
import { Badge } from "./ui";

export function SessionTable({ items, liveId }: { items: SessionSummary[]; liveId?: number | null }) {
  const gameName = useGameNames();
  const navigate = useNavigate();
  return (
    <table className="table session-table">
      <thead>
        <tr>
          <th>Session</th><th className="hide-sm">Started</th><th className="hide-sm">Length</th><th className="num">Laps</th>
          <th className="num">Best lap</th><th className="num hide-sm">Events</th><th className="num hide-sm">Radio</th><th />
        </tr>
      </thead>
      <tbody>
        {items.map((s) => (
          <tr key={s.id} className="clickable" tabIndex={0} onClick={() => navigate(`/sessions/${s.id}`)}
              onKeyDown={(e) => { if (e.key === "Enter") navigate(`/sessions/${s.id}`); }}>
            <td>
              <div className="session-cell">
                <span className="session-track">{s.track ?? "–"} {s.id === liveId ? <Badge tone="good" live>live</Badge> : null}</span>
                <span className="muted small">
                  {label(s.session_type)} · {gameName(s.game_id)}<span className="show-sm"> · {dateTime(s.started_at)}</span>
                </span>
              </div>
            </td>
            <td className="hide-sm">{dateTime(s.started_at)}</td>
            <td className="hide-sm">{duration(s.ended_at ? s.ended_at - s.started_at : null)}</td>
            <td className="num">{s.lap_count}</td>
            <td className="num">{lapTime(s.best_lap_ms)}</td>
            <td className="num hide-sm">{s.event_count}</td>
            <td className="num hide-sm">{s.turn_count}</td>
            <td className="row-go"><ChevronIcon /></td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
