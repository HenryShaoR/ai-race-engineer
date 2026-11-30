// The track map: the real outline once the player has driven a clean lap here (from the trace's
// world positions), else a schematic ring. Either way each car sits at its distance into the lap,
// so only the player's own positions are ever needed.

import type { FlagType, MarshalZone, StandingsDomain, TrackOutline } from "../lib/types";

const SIZE = 240;
const C = SIZE / 2;
const R = 92;
const PAD = 14;

const FLAG_COLORS: Partial<Record<FlagType, string>> = {
  yellow: "var(--warn)", double_yellow: "var(--warn)", red: "var(--bad)", green: "var(--good)", blue: "var(--info)",
};

/** Where a fraction of the lap is on the map, and the path along part of the lap. */
export interface Geometry {
  point: (frac: number) => [number, number];
  /** SVG path along the lap from ``from`` to ``to`` (fractions; ``to`` may wrap past the line). */
  segment: (from: number, to: number) => string;
  /** The whole lap as an SVG path. */
  track: string;
  /** Unit vector across the track at the start line. */
  normal: [number, number];
}

const wrap = (frac: number) => ((frac % 1) + 1) % 1;

/** Point on the ring for a fraction of the lap (0 = start/finish at the top, clockwise). */
export function ringPoint(frac: number, radius = R): [number, number] {
  const angle = frac * 2 * Math.PI - Math.PI / 2;
  return [C + radius * Math.cos(angle), C + radius * Math.sin(angle)];
}

export const RING: Geometry = {
  point: (frac) => ringPoint(frac),
  segment: (from, to) => {
    const [x1, y1] = ringPoint(from);
    const [x2, y2] = ringPoint(to);
    const large = (to - from + 1) % 1 > 0.5 ? 1 : 0;
    return `M ${x1} ${y1} A ${R} ${R} 0 ${large} 1 ${x2} ${y2}`;
  },
  track: `M ${C} ${C - R} A ${R} ${R} 0 1 1 ${C - 0.01} ${C - R} Z`,
  normal: [0, 1],
};

/** The outline's points ([x, z] every few metres from the line) scaled to fit the map, z downward. */
export function outlineGeometry(points: [number, number][]): Geometry {
  const xs = points.map((p) => p[0]);
  const zs = points.map((p) => p[1]);
  const [minX, maxX, minZ, maxZ] = [Math.min(...xs), Math.max(...xs), Math.min(...zs), Math.max(...zs)];
  const scale = (SIZE - 2 * PAD) / Math.max(maxX - minX, maxZ - minZ, 1);
  const offX = (SIZE - (maxX - minX) * scale) / 2;
  const offY = (SIZE - (maxZ - minZ) * scale) / 2;
  const pts = points.map(([x, z]): [number, number] => [offX + (x - minX) * scale, offY + (z - minZ) * scale]);
  const n = pts.length;
  const at = (i: number) => pts[((i % n) + n) % n];
  const point = (frac: number): [number, number] => {
    const pos = wrap(frac) * (n - 1);
    const i = Math.floor(pos);
    const [a, b] = [at(i), at(i + 1)];
    return [a[0] + (b[0] - a[0]) * (pos - i), a[1] + (b[1] - a[1]) * (pos - i)];
  };
  const segment = (from: number, to: number) => {
    const start = wrap(from) * (n - 1);
    const end = start + (wrap(to - from) || 1) * (n - 1);
    const path = [point(from)];
    for (let i = Math.ceil(start); i < end; i++) path.push(at(i));
    path.push(point(to));
    return "M " + path.map(([x, y]) => `${x.toFixed(1)} ${y.toFixed(1)}`).join(" L ");
  };
  const [dx, dy] = [at(1)[0] - at(0)[0], at(1)[1] - at(0)[1]];
  const len = Math.hypot(dx, dy) || 1;
  return {
    point, segment,
    track: "M " + pts.map(([x, y]) => `${x.toFixed(1)} ${y.toFixed(1)}`).join(" L ") + " Z",
    normal: [-dy / len, dx / len],
  };
}

function Zones({ zones, geo }: { zones: MarshalZone[]; geo: Geometry }) {
  return (
    <>
      {zones.map((zone, i) => {
        const color = FLAG_COLORS[zone.flag];
        if (!color) return null;
        const end = zones[i + 1]?.start_frac ?? 1;
        return <path key={i} d={geo.segment(zone.start_frac, end)} stroke={color} strokeWidth={8} fill="none"
                     strokeLinecap="round" strokeLinejoin="round" opacity={0.8} />;
      })}
    </>
  );
}

/** Where the player would rejoin after a pit stop, drawn as a hollow marker. */
export interface Ghost {
  distanceM: number;
  label: string;
}

function GhostMarker({ ghost, trackLengthM, geo }: { ghost: Ghost; trackLengthM: number; geo: Geometry }) {
  const [x, y] = geo.point(ghost.distanceM / trackLengthM);
  return (
    <g className="ghost">
      <title>{`After a pit stop now: ${ghost.label}`}</title>
      <circle cx={x} cy={y} r={9} fill="none" stroke="var(--accent)" strokeWidth={2} strokeDasharray="3 2" />
      <text x={x} y={y + 3} textAnchor="middle" fontSize={8} fill="var(--accent)">{ghost.label}</text>
    </g>
  );
}

export function TrackMap({ standings, trackLengthM, zones = [], ghost, outline }: {
  standings: StandingsDomain | undefined; trackLengthM: number | null | undefined; zones?: MarshalZone[];
  ghost?: Ghost | null; outline?: TrackOutline | null;
}) {
  if (!trackLengthM || !standings?.entries.length) {
    return <p className="empty">The map needs the track length and other cars' positions from the game.</p>;
  }
  const geo = outline && outline.points.length > 10 ? outlineGeometry(outline.points) : RING;
  const cars = standings.entries
    .filter((e) => e.lap_distance_m !== null && !e.in_pits)
    .map((e) => ({ ...e, frac: wrap((e.lap_distance_m as number) / trackLengthM) }))
    // The player is drawn last, on top.
    .sort((a, b) => Number(a.car_index === standings.player_car_index) - Number(b.car_index === standings.player_car_index));
  const inPits = standings.entries.filter((e) => e.in_pits).length;
  const [sx, sy] = geo.point(0);
  const [nx, ny] = geo.normal;
  return (
    <svg viewBox={`0 0 ${SIZE} ${SIZE}`} className="track-map" role="img" aria-label="Track map">
      <path d={geo.track} stroke="var(--border)" strokeWidth={geo === RING ? 10 : 6} fill="none" strokeLinejoin="round" />
      <Zones zones={zones} geo={geo} />
      <line x1={sx - nx * 9} y1={sy - ny * 9} x2={sx + nx * 9} y2={sy + ny * 9} stroke="var(--text)" strokeWidth={2} />
      {cars.map((car) => {
        const [x, y] = geo.point(car.frac);
        const me = car.car_index === standings.player_car_index;
        return (
          <g key={car.car_index}>
            <title>{`P${car.position} ${car.driver_name ?? ""}`}</title>
            <circle cx={x} cy={y} r={me ? 9 : 7} fill={me ? "var(--accent)" : "var(--panel-2)"} stroke={me ? "var(--text)" : "var(--muted)"} />
            <text x={x} y={y + 3} textAnchor="middle" fontSize={me ? 9 : 8} fill="var(--text)">{car.position}</text>
          </g>
        );
      })}
      {ghost ? <GhostMarker ghost={ghost} trackLengthM={trackLengthM} geo={geo} /> : null}
      {inPits ? <text x={4} y={SIZE - 4} fontSize={11} fill="var(--muted)">{inPits} in the pits</text> : null}
    </svg>
  );
}
