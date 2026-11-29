// A schematic track map: the lap as a ring (start/finish at the top, clockwise), each car at
// its distance into the lap. Games send no track coordinates, so the shape is not the circuit's.

import type { FlagType, MarshalZone, StandingsDomain } from "../lib/types";

const SIZE = 240;
const C = SIZE / 2;
const R = 92;

const FLAG_COLORS: Partial<Record<FlagType, string>> = {
  yellow: "var(--warn)", double_yellow: "var(--warn)", red: "var(--bad)", green: "var(--good)", blue: "var(--info)",
};

/** Point on the ring for a fraction of the lap (0 = start/finish at the top, clockwise). */
export function ringPoint(frac: number, radius = R): [number, number] {
  const angle = frac * 2 * Math.PI - Math.PI / 2;
  return [C + radius * Math.cos(angle), C + radius * Math.sin(angle)];
}

function arc(from: number, to: number): string {
  const [x1, y1] = ringPoint(from);
  const [x2, y2] = ringPoint(to);
  const large = (to - from + 1) % 1 > 0.5 ? 1 : 0;
  return `M ${x1} ${y1} A ${R} ${R} 0 ${large} 1 ${x2} ${y2}`;
}

function Zones({ zones }: { zones: MarshalZone[] }) {
  return (
    <>
      {zones.map((zone, i) => {
        const color = FLAG_COLORS[zone.flag];
        if (!color) return null;
        const end = zones[i + 1]?.start_frac ?? 1;
        return <path key={i} d={arc(zone.start_frac, end)} stroke={color} strokeWidth={10} fill="none" opacity={0.8} />;
      })}
    </>
  );
}

/** Where the player would rejoin after a pit stop, drawn as a hollow marker. */
export interface Ghost {
  distanceM: number;
  label: string;
}

function GhostMarker({ ghost, trackLengthM }: { ghost: Ghost; trackLengthM: number }) {
  const [x, y] = ringPoint(((ghost.distanceM / trackLengthM) % 1 + 1) % 1);
  return (
    <g className="ghost">
      <title>{`After a pit stop now: ${ghost.label}`}</title>
      <circle cx={x} cy={y} r={9} fill="none" stroke="var(--accent)" strokeWidth={2} strokeDasharray="3 2" />
      <text x={x} y={y + 3} textAnchor="middle" fontSize={8} fill="var(--accent)">{ghost.label}</text>
    </g>
  );
}

export function TrackMap({ standings, trackLengthM, zones = [], ghost }: {
  standings: StandingsDomain | undefined; trackLengthM: number | null | undefined; zones?: MarshalZone[];
  ghost?: Ghost | null;
}) {
  if (!trackLengthM || !standings?.entries.length) {
    return <p className="empty">The map needs the track length and other cars' positions from the game.</p>;
  }
  const cars = standings.entries
    .filter((e) => e.lap_distance_m !== null && !e.in_pits)
    .map((e) => ({ ...e, frac: (((e.lap_distance_m as number) / trackLengthM) % 1 + 1) % 1 }))
    // The player is drawn last, on top.
    .sort((a, b) => Number(a.car_index === standings.player_car_index) - Number(b.car_index === standings.player_car_index));
  const inPits = standings.entries.filter((e) => e.in_pits).length;
  const [sx1, sy1] = ringPoint(0, R - 12);
  const [sx2, sy2] = ringPoint(0, R + 12);
  return (
    <svg viewBox={`0 0 ${SIZE} ${SIZE}`} className="track-map" role="img" aria-label="Track map">
      <circle cx={C} cy={C} r={R} stroke="var(--border)" strokeWidth={10} fill="none" />
      <Zones zones={zones} />
      <line x1={sx1} y1={sy1} x2={sx2} y2={sy2} stroke="var(--text)" strokeWidth={2} />
      {cars.map((car) => {
        const [x, y] = ringPoint(car.frac);
        const me = car.car_index === standings.player_car_index;
        return (
          <g key={car.car_index}>
            <title>{`P${car.position} ${car.driver_name ?? ""}`}</title>
            <circle cx={x} cy={y} r={me ? 9 : 7} fill={me ? "var(--accent)" : "var(--panel-2)"} stroke={me ? "var(--text)" : "var(--muted)"} />
            <text x={x} y={y + 3} textAnchor="middle" fontSize={me ? 9 : 8} fill="var(--text)">{car.position}</text>
          </g>
        );
      })}
      {ghost ? <GhostMarker ghost={ghost} trackLengthM={trackLengthM} /> : null}
      {inPits ? <text x={C} y={C + 4} textAnchor="middle" fontSize={11} fill="var(--muted)">{inPits} in the pits</text> : null}
    </svg>
  );
}
