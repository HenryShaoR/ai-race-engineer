// A uPlot chart fed from a Ring. It redraws on animation frames, never through React state:
// the component renders once, then reads the ring directly.

import { memo, useEffect, useRef } from "react";
import uPlot from "uplot";
import "uplot/dist/uPlot.min.css";
import type { Ring } from "../lib/ring";

export interface SeriesSpec {
  label: string;
  color: string;
  scale?: string;
  digits?: number;
}

interface Props {
  ring: Ring;
  series: SeriesSpec[];
  /** Show the last `windowS` seconds. */
  windowS: number;
  height?: number;
}

function cssVar(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
}

/** Canvas strokes can't use CSS variables: resolve "var(--x)" to its current value. */
function color(value: string): string {
  const match = /^var\((--[\w-]+)\)$/.exec(value);
  return match ? cssVar(match[1]) : value;
}

function TimeSeriesImpl({ ring, series, windowS, height = 180 }: Props) {
  const host = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = host.current;
    if (!el) return;
    const scales = [...new Set(series.map((s) => s.scale ?? "y"))];
    const grid = { stroke: cssVar("--grid"), width: 1 };
    const opts: uPlot.Options = {
      width: el.clientWidth || 600,
      height,
      legend: { show: true, live: false },
      cursor: { show: false },
      scales: { x: { time: true } },
      axes: [
        { stroke: cssVar("--muted"), grid, ticks: grid },
        ...scales.map((scale, i) => ({
          scale, side: i === 0 ? 3 : 1, stroke: cssVar("--muted"), grid: { show: i === 0, ...grid }, ticks: grid,
        })),
      ],
      series: [
        {},
        ...series.map((s) => ({ label: s.label, stroke: color(s.color), width: 1.5, scale: s.scale ?? "y", spanGaps: false })),
      ],
    };
    const plot = new uPlot(opts, ring.columns() as uPlot.AlignedData, el);

    let frame = 0;
    let drawnLength = -1;
    let drawnLast = NaN;
    const draw = () => {
      frame = requestAnimationFrame(draw);
      if (ring.length === drawnLength && ring.lastX() === drawnLast) return;
      drawnLength = ring.length;
      drawnLast = ring.lastX();
      const data = ring.columns();
      plot.setData(data as uPlot.AlignedData, false);
      const end = data[0].length ? data[0][data[0].length - 1] : Date.now() / 1000;
      plot.setScale("x", { min: end - windowS, max: end });
    };
    frame = requestAnimationFrame(draw);

    const resize = new ResizeObserver(() => plot.setSize({ width: el.clientWidth, height }));
    resize.observe(el);
    return () => {
      cancelAnimationFrame(frame);
      resize.disconnect();
      plot.destroy();
    };
  }, [ring, series, windowS, height]);

  return <div ref={host} className="chart" />;
}

export const TimeSeries = memo(TimeSeriesImpl);
