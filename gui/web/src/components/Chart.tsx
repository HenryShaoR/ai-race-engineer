// A uPlot chart of fixed data (a past session), styled like the live TimeSeries, with optional
// shaded background bands (DRS, pit lane, yellow flags) and a cursor shared between charts.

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
  /** Draw as steps (e.g. gear). */
  stepped?: boolean;
}

export interface Band {
  from: number;
  to: number;
  color: string;
  /** Shade only the top or bottom half (two laps' bands on one chart). */
  half?: "top" | "bottom";
}

interface Props {
  x: number[];
  series: ChartSeries[];
  /** x is epoch seconds (a time axis) rather than a plain number. */
  time?: boolean;
  xLabel?: string;
  height?: number;
  /** Format the first y scale's values (e.g. lap times). */
  yFormat?: (v: number) => string;
  /** Fixed range for the first y scale (e.g. 0-100 for pedals). */
  yRange?: [number, number];
  bands?: Band[];
  /** Charts with the same key move their cursors together. */
  syncKey?: string;
}

function cssVar(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
}

export function resolveColor(value: string): string {
  const match = /^var\((--[\w-]+)\)$/.exec(value);
  return match ? cssVar(match[1]) : value;
}

function bandsPlugin(bands: Band[]): uPlot.Plugin {
  return {
    hooks: {
      drawClear: (u: uPlot) => {
        const { ctx, bbox } = u;
        ctx.save();
        ctx.globalAlpha = 0.18;
        for (const band of bands) {
          const x0 = Math.max(bbox.left, u.valToPos(band.from, "x", true));
          const x1 = Math.min(bbox.left + bbox.width, u.valToPos(band.to, "x", true));
          if (x1 <= x0) continue;
          const half = bbox.height / 2;
          const top = band.half === "bottom" ? bbox.top + half : bbox.top;
          ctx.fillStyle = resolveColor(band.color);
          ctx.fillRect(x0, top, Math.max(1, x1 - x0), band.half ? half : bbox.height);
        }
        ctx.restore();
      },
    },
  };
}

function axes(series: ChartSeries[], xLabel: string | undefined, yFormat: Props["yFormat"]): uPlot.Axis[] {
  const scales = [...new Set(series.map((s) => s.scale ?? "y"))];
  const grid = { stroke: cssVar("--grid"), width: 1 };
  const x: uPlot.Axis = { stroke: cssVar("--muted"), grid, ticks: grid };
  if (xLabel) x.label = xLabel;
  return [x, ...scales.map((scale, i) => {
    const axis: uPlot.Axis = { scale, side: i === 0 ? 3 : 1, stroke: cssVar("--muted"), grid: { show: i === 0, ...grid }, ticks: grid };
    // Only set what differs: an explicit undefined would replace uPlot's own default.
    if (yFormat && i === 0) {
      axis.values = (_u, vals) => vals.map(yFormat);
      axis.size = 70;
    }
    return axis;
  })];
}

function ChartImpl({ x, series, time = false, xLabel, height = 220, yFormat, yRange, bands, syncKey }: Props) {
  const host = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = host.current;
    if (!el || x.length === 0) return;
    const firstScale = series[0]?.scale ?? "y";
    const scales: uPlot.Scales = { x: { time } };
    if (yRange) scales[firstScale] = { range: yRange };
    const opts: uPlot.Options = {
      width: el.clientWidth || 600,
      height,
      legend: { show: true, live: true },
      cursor: { drag: { x: true, y: false }, ...(syncKey ? { sync: { key: syncKey } } : {}) },
      scales,
      axes: axes(series, xLabel, yFormat),
      plugins: bands?.length ? [bandsPlugin(bands)] : [],
      series: [
        {},
        ...series.map((s) => ({
          label: s.label, stroke: resolveColor(s.color), width: s.points ? 0 : 1.5, scale: s.scale ?? "y",
          // Two laps sampled at different distances interleave: join each line across the other's points.
          spanGaps: true,
          ...(s.stepped ? { paths: uPlot.paths.stepped!({ align: 1 }) } : {}),
          points: s.points ? { show: true, size: 7, fill: resolveColor(s.color) } : { show: false },
          value: (_u: uPlot, v: number | null) => {
            if (v === null || v === undefined) return "–";
            return yFormat && (s.scale ?? "y") === firstScale ? yFormat(v) : v.toFixed(s.digits ?? 1);
          },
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
  }, [x, series, time, xLabel, height, yFormat, yRange, bands, syncKey]);

  return x.length === 0 ? <p className="empty">No data for this chart.</p> : <div ref={host} className="chart" />;
}

export const Chart = memo(ChartImpl);
