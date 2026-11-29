// A past session's laps: the lap table (bests, deltas, stints, fuel) and per-lap charts.

import { useMemo } from "react";
import { DASH, label, lapTime, num } from "../lib/format";
import { type LapAnalysis, type LapRow, racePaceMs } from "../lib/laps";
import { Chart, type ChartSeries } from "./Chart";
import { Empty, Stat } from "./ui";

const lapAxis = (v: number) => lapTime(v);

function delta(ms: number | null): string {
  if (ms === null) return DASH;
  return ms === 0 ? "best" : `+${(ms / 1000).toFixed(3)}`;
}

function SectorCell({ ms, best }: { ms: number | null; best: number | null }) {
  return <td className={ms !== null && ms === best ? "best" : ""}>{ms ? (ms / 1000).toFixed(3) : DASH}</td>;
}

function LapTableRow({ row, analysis, first }: { row: LapRow; analysis: LapAnalysis; first: boolean }) {
  const stint = analysis.stints[row.stint - 1];
  const positions = row.position_start !== null || row.position_end !== null
    ? `${row.position_start ?? DASH} → ${row.position_end ?? DASH}` : DASH;
  return (
    <tr className={first && row.stint > 1 ? "stint-start" : ""}>
      <td>{row.lap_number}</td>
      <td className={row.best ? "best" : row.is_valid ? "" : "invalid"} title={row.is_valid ? "" : "Invalid lap"}>
        {lapTime(row.lap_time_ms)}
      </td>
      <td>{delta(row.delta_ms)}</td>
      <SectorCell ms={row.sector1_ms} best={analysis.bestSectors[0]} />
      <SectorCell ms={row.sector2_ms} best={analysis.bestSectors[1]} />
      <SectorCell ms={row.sector3_ms} best={analysis.bestSectors[2]} />
      <td>{first ? `${row.stint} · ${label(stint?.compound) }` : ""}</td>
      <td>{num(row.fuel_used_kg, 2, " kg")}</td>
      <td>{positions}</td>
    </tr>
  );
}

export function LapTable({ analysis }: { analysis: LapAnalysis }) {
  if (analysis.rows.length === 0) return <Empty>No completed laps in this session.</Empty>;
  return (
    <table className="table compact">
      <thead>
        <tr><th>Lap</th><th>Time</th><th>Gap to best</th><th>S1</th><th>S2</th><th>S3</th><th>Stint</th><th>Fuel used</th><th>Position</th></tr>
      </thead>
      <tbody>
        {analysis.rows.map((row, i) => (
          <LapTableRow key={row.lap_number} row={row} analysis={analysis}
                       first={i === 0 || analysis.rows[i - 1].stint !== row.stint} />
        ))}
      </tbody>
    </table>
  );
}

export function LapSummary({ analysis }: { analysis: LapAnalysis }) {
  const used = analysis.rows.map((r) => r.fuel_used_kg).filter((v): v is number => v !== null);
  const theoretical = analysis.bestSectors.every((s) => s !== null)
    ? (analysis.bestSectors as number[]).reduce((a, b) => a + b, 0) : null;
  return (
    <div className="stats-row">
      <Stat label="Best lap" value={lapTime(analysis.bestLapMs)} />
      <Stat label="Best sectors combined" value={lapTime(theoretical)} />
      <Stat label="Race pace" value={lapTime(racePaceMs(analysis.rows))} />
      <Stat label="Fuel per lap" value={used.length ? num(used.reduce((a, b) => a + b, 0) / used.length, 2, " kg") : DASH} />
      <Stat label="Stints" value={analysis.stints.length || DASH} />
    </div>
  );
}

export function LapCharts({ analysis }: { analysis: LapAnalysis }) {
  const { x, times, fuel } = useMemo(() => {
    const rows = analysis.rows;
    return {
      x: rows.map((r) => r.lap_number),
      times: [
        { label: "Valid lap", color: "var(--series-1)", points: true,
          values: rows.map((r) => (r.is_valid && r.lap_time_ms ? r.lap_time_ms : null)) },
        { label: "Invalid lap", color: "var(--bad)", points: true,
          values: rows.map((r) => (!r.is_valid && r.lap_time_ms ? r.lap_time_ms : null)) },
      ] satisfies ChartSeries[],
      fuel: [{ label: "Fuel used (kg)", color: "var(--series-2)", values: rows.map((r) => r.fuel_used_kg), digits: 2, points: true }],
    };
  }, [analysis]);
  if (x.length === 0) return null;
  return (
    <div className="grid two">
      <div><h2>Lap times</h2><Chart x={x} series={times} xLabel="Lap" yFormat={lapAxis} /></div>
      <div><h2>Fuel per lap</h2><Chart x={x} series={fuel} xLabel="Lap" /></div>
    </div>
  );
}
