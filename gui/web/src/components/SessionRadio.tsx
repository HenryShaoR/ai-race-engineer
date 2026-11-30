// A past session's radio log (with tool calls and latency) and its timeline of events and radio.

import { useState } from "react";
import { clock, label } from "../lib/format";
import type { ConversationTurn, RaceEvent, TimelineItem } from "../lib/types";
import { Empty } from "./ui";

function toolName(call: Record<string, unknown>): string {
  return String(call.name ?? call.tool ?? "tool");
}

function Latency({ latency }: { latency: Record<string, number> }) {
  const entries = Object.entries(latency).filter(([, ms]) => typeof ms === "number");
  if (!entries.length) return null;
  return <>{entries.map(([k, ms]) => <span key={k} className="chip" title="Latency">{label(k)} {Math.round(ms)} ms</span>)}</>;
}

export function TurnView({ turn }: { turn: ConversationTurn }) {
  return (
    <div className={`radio-turn${turn.cancelled ? " cancelled" : ""}`}>
      <div>
        <span className="who">{clock(turn.created_at)}{turn.lap !== null ? ` · L${turn.lap}` : ""} · {label(turn.turn_kind)}</span>
        {turn.cancelled ? <span className="chip">cancelled</span> : null}
        {turn.model ? <span className="chip">{turn.model}</span> : null}
      </div>
      {turn.text_in ? <div className="driver">{turn.text_in}</div> : null}
      {turn.text_out ? <div className="engineer">{turn.text_out}</div> : null}
      <div>
        {turn.tool_calls.map((call, i) => (
          <span key={i} className="chip" title={JSON.stringify(call.arguments ?? call.args ?? {})}>{toolName(call)}()</span>
        ))}
        <Latency latency={turn.latency_ms} />
      </div>
    </div>
  );
}

export function RadioTab({ turns }: { turns: ConversationTurn[] }) {
  if (turns.length === 0) return <Empty>The engineer did not talk in this session.</Empty>;
  return <div>{turns.map((t) => <TurnView key={t.id} turn={t} />)}</div>;
}

/** A few of an event's payload values, e.g. "position 4 → 3". */
export function eventSummary(ev: RaceEvent): string {
  return Object.entries(ev.payload ?? {})
    .filter(([, v]) => v !== null && typeof v !== "object")
    .slice(0, 4)
    .map(([k, v]) => `${label(k).toLowerCase()} ${typeof v === "number" && !Number.isInteger(v) ? v.toFixed(2) : v}`)
    .join(" · ");
}

export function TimelineTab({ items }: { items: TimelineItem[] }) {
  const [show, setShow] = useState<"all" | "event" | "turn">("all");
  const shown = show === "all" ? items : items.filter((i) => i.kind === show);
  // What the engineer said about each event, shown on the event's row.
  const said = new Map(items.flatMap((i) => (i.kind === "turn" && i.event_id != null ? [[i.event_id, i.text_out] as const] : [])));
  return (
    <>
      <div className="chart-controls">
        <span className="segmented">
          {(["all", "event", "turn"] as const).map((k) => (
            <button key={k} className={show === k ? "on" : ""} onClick={() => setShow(k)}>
              {k === "all" ? "Everything" : k === "event" ? "Events" : "Radio"}
            </button>
          ))}
        </span>
      </div>
      {shown.length === 0 ? <Empty>Nothing recorded.</Empty> : (
        <table className="table compact">
          <thead><tr><th>Time</th><th>Lap</th><th>What</th><th>Details</th></tr></thead>
          <tbody>
            {shown.map((item) => (
              <tr key={`${item.kind}-${item.id}`}>
                <td>{clock(item.at)}</td>
                <td>{item.lap ?? "–"}</td>
                {item.kind === "event" ? (
                  <>
                    <td className={item.critical ? "bad-text" : ""}>{label(item.type)}</td>
                    <td className="muted">
                      {eventSummary(item)}
                      {said.get(item.id) ? <div className="engineer">Said: {said.get(item.id)}</div> : null}
                    </td>
                  </>
                ) : (
                  <>
                    <td>Radio · {label(item.turn_kind)}</td>
                    <td className="wrap">{[item.text_in, item.text_out].filter(Boolean).join(" → ")}</td>
                  </>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  );
}
