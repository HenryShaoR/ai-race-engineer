-- Canonical SQLite schema for AI Race Engineer (WAL mode).
-- Sampler owns: sessions, current_state, laps, samples, events, heartbeat (and traces, migration 005; pit_stops, 006).
-- App owns: subscriptions, settings.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY,
    name       TEXT    NOT NULL,
    applied_at REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_uid  TEXT,
    game_id      TEXT    NOT NULL,
    track        TEXT,
    session_type TEXT    NOT NULL,
    started_at   REAL    NOT NULL,
    ended_at     REAL,
    capabilities TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS current_state (
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    domain     TEXT    NOT NULL,
    payload    TEXT    NOT NULL,
    updated_at REAL    NOT NULL,
    seq        INTEGER NOT NULL,
    PRIMARY KEY (session_id, domain)
);

CREATE TABLE IF NOT EXISTS laps (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id       INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    lap_number       INTEGER NOT NULL,
    driver_car_index INTEGER NOT NULL,
    lap_time_ms      INTEGER,
    sector1_ms       INTEGER,
    sector2_ms       INTEGER,
    sector3_ms       INTEGER,
    compound         TEXT,
    fuel_start_kg    REAL,
    fuel_end_kg           REAL,
    is_valid              INTEGER NOT NULL DEFAULT 1,
    recorded_at           REAL    NOT NULL,
    completed_game_time_s REAL,
    UNIQUE (session_id, driver_car_index, lap_number)
);

CREATE TABLE IF NOT EXISTS samples (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    lap_number  INTEGER,
    sector      INTEGER,
    recorded_at REAL    NOT NULL,
    game_time_s REAL,
    payload     TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    type        TEXT    NOT NULL,
    priority    INTEGER NOT NULL,
    lap         INTEGER,
    created_at  REAL    NOT NULL,
    valid_until REAL,
    dedupe_key  TEXT,
    game_time_s REAL,
    payload     TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS heartbeat (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    updated_at REAL NOT NULL,
    game_id    TEXT,
    status     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    session_id      INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    event_type      TEXT    NOT NULL,
    subscribed      INTEGER NOT NULL DEFAULT 1,
    params          TEXT,
    muted_until_lap INTEGER,
    PRIMARY KEY (session_id, event_type)
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_session_id ON events (session_id, id);
CREATE INDEX IF NOT EXISTS idx_laps_session_lap ON laps (session_id, lap_number);
CREATE INDEX IF NOT EXISTS idx_samples_session_time ON samples (session_id, recorded_at);
CREATE INDEX IF NOT EXISTS idx_laps_session_game_time ON laps (session_id, completed_game_time_s);
CREATE INDEX IF NOT EXISTS idx_samples_session_game_time ON samples (session_id, game_time_s);
CREATE INDEX IF NOT EXISTS idx_events_session_game_time ON events (session_id, game_time_s);
