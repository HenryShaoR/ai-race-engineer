-- Migration 005: a compact 10 Hz trace of the player's driving (pedals, speed, ERS, status)
-- for lap comparison; the 2 Hz samples table keeps the full domain snapshots.

CREATE TABLE IF NOT EXISTS traces (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id       INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    lap_number       INTEGER,
    recorded_at      REAL    NOT NULL,
    game_time_s      REAL,
    lap_distance_m   REAL,
    speed_kph        REAL,
    throttle_pct     REAL,
    brake_pct        REAL,
    gear             INTEGER,
    ers_store_pct    REAL,
    ers_deployed_j   REAL,
    ers_mode         TEXT,
    -- Bits: 1 DRS open, 2 in the pits, 4 yellow flag, 8 safety car, 16 overtake mode / overtake ERS deploy.
    status           INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_traces_session_lap ON traces (session_id, lap_number, id);
CREATE INDEX IF NOT EXISTS idx_traces_session_game_time ON traces (session_id, game_time_s);
