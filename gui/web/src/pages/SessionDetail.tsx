// One past (or running) session: overview, laps, telemetry, radio and timeline.

import { useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { SessionDebrief } from "../components/SessionDebrief";
import { LapCharts, LapSummary, LapTable } from "../components/SessionLaps";
import { RadioTab, TimelineTab } from "../components/SessionRadio";
import { TelemetryTab } from "../components/SessionTelemetry";
import { BackIcon, PlayIcon } from "../components/icons";
import { Badge, Card, Stat } from "../components/ui";
import { api, useApi } from "../lib/api";
import { dateTime, duration, label, num } from "../lib/format";
import { useGameNames } from "../lib/games";
import { analyseLaps } from "../lib/laps";
import type { ConversationTurn, Lap, SessionDetail as Detail, TimelineItem } from "../lib/types";
import { useIsHost, useLive } from "../stores/live";

const TABS = [
  { key: "overview", title: "Overview" },
  { key: "laps", title: "Laps" },
  { key: "telemetry", title: "Telemetry" },
  { key: "radio", title: "Radio" },
  { key: "timeline", title: "Timeline" },
] as const;
type TabKey = (typeof TABS)[number]["key"];
const HOST_ONLY_TABS: ReadonlySet<TabKey> = new Set(["radio"]); // the radio is not telemetry

function DeleteButton({ sid }: { sid: number }) {
  const navigate = useNavigate();
  const [error, setError] = useState<string | null>(null);
  const remove = async () => {
    if (!window.confirm("Delete this session with its laps, telemetry, events and radio? This cannot be undone.")) return;
    try {
      await api.del(`/api/sessions/${sid}`);
      navigate("/sessions");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };
  return (
    <>
      <button className="danger" onClick={remove}>Delete session</button>
      {error ? <span className="bad-text">{error}</span> : null}
    </>
  );
}

function Header({ detail }: { detail: Detail }) {
  const isHost = useIsHost();
  const gameName = useGameNames();
  const live = useLive((s) => s.session?.id === detail.id && !detail.ended_at);
  return (
    <div className="detail-head">
      <div className="page-head-text">
        <Link className="back-link" to="/sessions"><BackIcon />Sessions</Link>
        <h1>{detail.track ?? "Unknown track"} {live ? <Badge tone="good" live>recording</Badge> : null}</h1>
        <span className="muted">{label(detail.session_type)} · {gameName(detail.game_id)} · {dateTime(detail.started_at)}</span>
      </div>
      <div className="page-head-actions">
        {isHost ? <DeleteButton sid={detail.id} /> : null}
        <Link className="button primary" to={`/sessions/${detail.id}/playback`}><PlayIcon />Play back</Link>
      </div>
    </div>
  );
}

function Overview({ detail, laps }: { detail: Detail; laps: Lap[] }) {
  const analysis = useMemo(() => analyseLaps(laps), [laps]);
  const length = detail.state?.track_length_m;
  return (
    <>
      <div className="stats-row">
        <Stat label="Length" value={duration(detail.ended_at ? detail.ended_at - detail.started_at : null)} />
        <Stat label="Laps" value={detail.lap_count} />
        <Stat label="Track length" value={length ? num(length / 1000, 2, " km") : "–"} />
        <Stat label="Events" value={detail.event_count} />
        <Stat label="Radio" value={detail.turn_count} />
      </div>
      <LapSummary analysis={analysis} />
      {detail.ended_at ? <SessionDebrief sid={detail.id} /> : null}
      <LapCharts analysis={analysis} />
    </>
  );
}

function TabBody({ tab, detail, laps }: { tab: TabKey; detail: Detail; laps: Lap[] }) {
  const sid = detail.id;
  const turns = useApi<{ items: ConversationTurn[] }>(tab === "radio" ? `/api/sessions/${sid}/conversation` : null);
  const timeline = useApi<{ items: TimelineItem[] }>(tab === "timeline" ? `/api/sessions/${sid}/timeline` : null);
  const analysis = useMemo(() => analyseLaps(laps), [laps]);
  switch (tab) {
    case "overview": return <Overview detail={detail} laps={laps} />;
    case "laps": return <LapTable analysis={analysis} />;
    case "telemetry": return (
      <TelemetryTab sid={sid} laps={laps} fastest={analysis.rows.find((r) => r.best)?.lap_number ?? null}
                    trackLengthM={detail.state?.track_length_m ?? null} />
    );
    case "radio": return turns.data ? <RadioTab turns={turns.data.items} /> : <p className="muted">{turns.error ?? "Loading…"}</p>;
    case "timeline": return timeline.data ? <TimelineTab items={timeline.data.items} /> : <p className="muted">{timeline.error ?? "Loading…"}</p>;
  }
}

export function SessionDetail() {
  const isHost = useIsHost();
  const { sid } = useParams();
  const profile = useLive((s) => s.dbProfile);
  const base = `/api/sessions/${sid}`;
  // The page shows the current database; switching it reloads (the id may now be another session).
  const detail = useApi<Detail>(`${base}?db=${profile}`);
  const laps = useApi<{ items: Lap[] }>(`${base}/laps?db=${profile}`);
  const [tab, setTab] = useState<TabKey>("overview");

  if (detail.error) {
    return <div className="page"><Card title="Session"><p className="bad-text">{detail.error}</p><Link to="/sessions">Back to sessions</Link></Card></div>;
  }
  if (!detail.data) return <div className="page"><p className="muted">Loading…</p></div>;
  return (
    <div className="page">
      <Header detail={detail.data} />
      <nav className="tabs">
        {TABS.filter((t) => isHost || !HOST_ONLY_TABS.has(t.key)).map((t) => <button key={t.key} className={tab === t.key ? "on" : ""} onClick={() => setTab(t.key)}>{t.title}</button>)}
      </nav>
      <section className="tab-body">
        <TabBody tab={tab} detail={detail.data} laps={laps.data?.items ?? []} />
      </section>
    </div>
  );
}
