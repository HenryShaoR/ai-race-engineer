// A uPlot chart of fixed data (a past session), styled like the live TimeSeries.

import { memo, useEffect, useRef } from "react";
import uPlot from "uplot";
import "uplot/dist/uPlot.min.css";

export interface ChartSeries {
  label: string;
  color: string;
  values: (number | null)[];
  scale?: string;
  digits?: number;
  /** Draw points only (e.g. one value per lap). */
  points?: boolean;
}

interface Props {
  x: number[];
  series: ChartSeries[];
  /** x is epoch seconds (a time axis) rather than a plain number. */
  time?: boolean;
  xLabel?: string;
  height?: number;
  /** Format y values on the axis (e.g. lap times). */
  yFormat?: (v: number) => string;
}

function cssVar(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
}

function color(value: string): string {
  const match = /^var\((--[\w-]+)\)$/.exec(value);
  return match ? cssVar(match[1]) : value;
}

function ChartImpl({ x, series, time = false, xLabel, height = 220, yFormat }: Props) {
  const host = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = host.current;
    if (!el || x.length === 0) return;
    const scales = [...new Set(series.map((s) => s.scale ?? "y"))];
    const grid = { stroke: cssVar("--grid"), width: 1 };
    const opts: uPlot.Options = {
      width: el.clientWidth || 600,
      height,
      legend: { show: true, live: true },
      cursor: { drag: { x: true, y: false } },
      scales: { x: { time } },
      axes: [
        { stroke: cssVar("--muted"), grid, ticks: grid, label: xLabel },
        ...scales.map((scale, i) => ({
          scale, side: i === 0 ? 3 : 1, stroke: cssVar("--muted"), grid: { show: i === 0, ...grid }, ticks: grid,
          values: yFormat && i === 0 ? (_u: uPlot, vals: number[]) => vals.map(yFormat) : undefined,
          size: yFormat && i === 0 ? 70 : undefined,
        })),
      ],
      series: [
        {},
        ...series.map((s) => ({
          label: s.label, stroke: color(s.color), width: s.points ? 0 : 1.5, scale: s.scale ?? "y",
          points: s.points ? { show: true, size: 7, fill: color(s.color) } : { show: false },
          value: (_u: uPlot, v: number | null) => (v === null ? "–" : yFormat && (s.scale ?? "y") === scales[0] ? yFormat(v) : v.toFixed(s.digits ?? 1)),
        })),
      ],
    };
    const data = [x, ...series.map((s) => s.values)] as uPlot.AlignedData;
    const plot = new uPlot(opts, data, el);
    const resize = new ResizeObserver(() => plot.setSize({ width: el.clientWidth, height }));
    resize.observe(el);
    return () => {
      resize.disconnect();
      plot.destroy();
    };
  }, [x, series, time, xLabel, height, yFormat]);

  return x.length === 0 ? <p className="empty">No data for this chart.</p> : <div ref={host} className="chart" />;
}

export const Chart = memo(ChartImpl);
