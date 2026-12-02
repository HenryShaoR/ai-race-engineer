// Mirrors of what the backend sends: canonical domains (racing/common/canonical.py) and DB rows.

export type FlagType =
  | "none" | "green" | "yellow" | "double_yellow" | "blue" | "red"
  | "chequered" | "white" | "black" | "orange" | "penalty";

export interface SessionDomain {
  game_id: string;
  session_uid: string;
  session_type: string;
  track_name: string | null;
  total_laps: number | null;
  session_time_left_s: number | null;
  track_length_m: number | null;
}

export interface DriverStanding {
  car_index: number;
  driver_name: string | null;
  position: number;
  current_lap: number;
  lap_distance_m: number | null;
  last_lap_ms: number | null;
  best_lap_ms: number | null;
  gap_to_leader_s: number | null;
  gap_to_car_ahead_s: number | null;
  in_pits: boolean;
  tyre_compound: string | null;
  pit_stops: number | null;
  /** The car's best time in each sector this session, where the game reports it (F1). */
  best_sectors_ms?: (number | null)[] | null;
}

export interface StandingsDomain {
  player_car_index: number | null;
  entries: DriverStanding[];
}

export interface OwnCarDomain {
  position: number | null;
  current_lap: number | null;
  current_lap_time_ms: number | null;
  last_lap_time_ms: number | null;
  best_lap_time_ms: number | null;
  sector: number | null;
  sector1_time_ms: number | null;
  sector2_time_ms: number | null;
  current_lap_invalid: boolean | null;
  lap_distance_m?: number | null;
  speed_kph: number | null;
  gear: number | null;
  rpm: number | null;
  in_pits: boolean | null;
  pit_limiter: boolean | null;
  drs_active: boolean | null;
  tc_level: number | null;
  abs_level: number | null;
  brake_bias_pct: number | null;
}

export interface FuelDomain {
  fuel_in_tank_kg: number | null;
  fuel_capacity_kg: number | null;
  fuel_remaining_laps: number | null;
  fuel_margin_laps: number | null;
  virtual_energy_pct: number | null;
}

export interface TyreCorner {
  wear_pct: number | null;
  surface_temp_c: number | null;
  inner_temp_c: number | null;
  pressure_psi: number | null;
  brake_temp_c: number | null;
  /** Each corner's compound, from games where one tyre can be changed on its own (AMS2, rF2, LMU). */
  compound?: string | null;
}

export interface TyresDomain {
  compound: string | null;
  visual_compound: string | null;
  age_laps: number | null;
  fl: TyreCorner;
  fr: TyreCorner;
  rl: TyreCorner;
  rr: TyreCorner;
}

export interface WeatherDomain {
  air_temp_c: number | null;
  track_temp_c: number | null;
  weather_condition: string | null;
  rain_pct: number | null;
}

export interface MarshalZone {
  /** Where the zone starts, as a fraction of the lap. */
  start_frac: number;
  flag: FlagType;
}

export interface FlagsDomain {
  flag: FlagType;
  safety_car: string;
  sector_flags: FlagType[];
  marshal_zones?: MarshalZone[];
}

export interface Domains {
  session?: SessionDomain;
  standings?: StandingsDomain;
  own_car?: OwnCarDomain;
  fuel?: FuelDomain;
  tyres?: TyresDomain;
  weather?: WeatherDomain;
  flags?: FlagsDomain;
}
export type DomainName = keyof Domains;

export interface DomainRow {
  domain: DomainName;
  payload: unknown;
  updated_at: number;
  seq: number;
}

export interface SessionRow {
  id: number;
  session_uid: string | null;
  game_id: string;
  track: string | null;
  session_type: string | null;
  started_at: number;
  ended_at: number | null;
}

export interface SessionSummary extends SessionRow {
  lap_count: number;
  best_lap_ms: number | null;
  event_count: number;
  turn_count: number;
}

export interface Heartbeat {
  status: string;
  game_id: string | null;
  updated_at: number;
  age_s?: number;
}

export interface RaceEvent {
  id: number;
  session_id: number;
  type: string;
  priority: number;
  lap: number | null;
  created_at: number;
  valid_until: number | null;
  payload: Record<string, unknown>;
  critical: boolean;
}

export interface ConversationTurn {
  id: number;
  session_id: number | null;
  created_at: number;
  lap: number | null;
  turn_kind: string;
  provider: string | null;
  model: string | null;
  text_in: string | null;
  text_out: string | null;
  tool_calls: Record<string, unknown>[];
  cancelled: boolean;
  latency_ms: Record<string, number>;
  /** The event a callout or proactive turn spoke about. */
  event_id?: number | null;
}

export type ProcName = "sampler" | "agent";
export type ProcStateName = "stopped" | "running" | "stopping" | "exited" | "crashed";

export interface ProcInfo {
  name: ProcName;
  state: ProcStateName;
  pid: number | null;
  exit_code: number | null;
  started_at: number | null;
  argv: string[];
  db_profile?: string;
  mode?: string;
  replay?: string | null;
  speed?: number;
  fake?: boolean;
}

export interface LogLine {
  ts: number;
  stream: "stdout" | "stderr" | "gui";
  text: string;
}

export interface Recording {
  path: string;
  name: string;
  size: number;
  mtime: number;
}

/** The host is the PC running the GUI (full access); every other device is a viewer (telemetry only). */
export type Role = "host" | "viewer";

export interface Status {
  role: Role;
  db_profile: "live" | "replay";
  heartbeat: Heartbeat | null;
  active_session: SessionRow | null;
  // Only the host gets these.
  db_path?: string;
  config_error?: string | null;
  processes?: ProcInfo[];
}

// What the running engineer publishes (RaceEngineerAgent.status in racing/app/agent/engineer.py).
export interface AgentStatus {
  updated_at: number;
  pid: number;
  running: boolean;
  backend: string;
  provider: string | null;
  model: string | null;
  game_id: string | null;
  session_id: number | null;
  speaking: { kind: string; event_type: string | null } | null;
  queued: number;
  ptt: {
    source: string | null; held: boolean; recording: boolean; level_dbfs: number | null; ambient_dbfs: number | null;
    min_rms_dbfs: number; max_gate_dbfs: number;
  } | null;
  policy: { decisions: number; dropped_expired: number; dropped_duplicate: number; dropped_throttled: number };
  turns: number;
  /** The callout clips it can play (voice tests). */
  callout_clips: string[];
}

/** What the engineer did with one event (EventPolicy's action and reason). */
export interface AgentDecision {
  id: number;
  session_id: number | null;
  event_id: number | null;
  event_type: string;
  lap: number | null;
  created_at: number;
  action: "speak_fixed" | "inject_and_respond" | "inject_silent" | "drop";
  reason: string;
}

export interface AgentCommand {
  id: number;
  kind: string;
  status: "pending" | "running" | "done" | "failed" | "expired";
  result: { text_out?: string | null; error?: string } | null;
}

// Server -> client WebSocket messages (racing/gui/live.py).
export type ServerMessage =
  | {
      t: "hello";
      db_profile: string;
      processes: ProcInfo[];
      session: SessionRow | null;
      heartbeat: Heartbeat | null;
      domains: Partial<Record<DomainName, DomainRow>>;
      events: RaceEvent[];
      turns: ConversationTurn[];
      agent_status?: AgentStatus | null;
      decisions?: AgentDecision[];
    }
  | { t: "session"; session: SessionRow | null }
  | { t: "session_info"; session: SessionRow | null }
  | { t: "profile"; db_profile: string }
  | { t: "state"; sid: number; domains: Partial<Record<DomainName, DomainRow>> }
  | ({ t: "heartbeat" } & Heartbeat)
  | { t: "event"; event: RaceEvent }
  | { t: "turn"; turn: ConversationTurn }
  | { t: "proc"; proc: ProcInfo }
  | { t: "log"; proc: ProcName; lines: LogLine[] }
  | { t: "agent_status"; status: AgentStatus }
  | { t: "decision"; decision: AgentDecision };

// A track's outline from the player's fastest clean lap there (racing/app/harness/repositories/track_outline.py).
export interface TrackOutline {
  game_id: string;
  track: string;
  session_id: number;
  lap_number: number;
  lap_time_ms: number;
  length_m: number;
  step_m: number;
  /** [x, z] every step_m metres from the start line; drawn with z downward. */
  points: [number, number][];
}

// The engineer's get_pit_rejoin_estimate (racing/app/harness/services/pit_rejoin.py).
export interface RejoinCar {
  driver_name: string | null;
  position_now: number | null;
  car_index: number;
  gap_s: number;
  in_pits_now: boolean;
}

export interface PitEstimate {
  current_position: number | null;
  estimated_position: number;
  car_ahead: RejoinCar | null;
  car_behind: RejoinCar | null;
  total_time_lost_s: number;
  breakdown: {
    drive_through_s: number;
    stationary_s: number;
    stationary_source: string;
    penalties_s: number;
  };
  rejoin_lap_distance_m: number | null;
  notes: string[];
}

// Session detail (racing/gui/routes/sessions.py).
export interface SessionDetail extends SessionSummary {
  capabilities: Record<string, string>;
  state: SessionDomain | null;
}

export interface Lap {
  lap_number: number;
  lap_time_ms: number | null;
  sector1_ms: number | null;
  sector2_ms: number | null;
  sector3_ms: number | null;
  compound: string | null;
  fuel_start_kg: number | null;
  fuel_end_kg: number | null;
  is_valid: boolean;
  recorded_at: number;
  position_start: number | null;
  position_end: number | null;
}

export interface SampleColumns {
  recorded_at: number[];
  game_time_s: (number | null)[];
  lap: (number | null)[];
  fields: Record<string, (number | null)[]>;
  total: number;
  stride: number;
}

export type TimelineItem =
  | ({ kind: "event"; at: number } & RaceEvent)
  | ({ kind: "turn"; at: number } & ConversationTurn);
