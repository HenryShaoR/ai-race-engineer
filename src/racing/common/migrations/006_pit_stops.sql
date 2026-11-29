-- Migration 006: every car's pit-lane visits (from the standings), so the engineer can
-- estimate what a stop costs and where the player would rejoin.

CREATE TABLE IF NOT EXISTS pit_stops (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id          INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    car_index           INTEGER NOT NULL,
    is_player           INTEGER NOT NULL DEFAULT 0,
    lap                 INTEGER,
    entered_at          REAL    NOT NULL,
    exited_at           REAL    NOT NULL,
    entered_game_time_s REAL,
    entry_distance_m    REAL,
    exit_distance_m     REAL,
    -- Time the player's car stood still in the pit lane (speed under 1 km/h). NULL for other
    -- cars: games freeze their lap distance in the pit lane and send no speed for them.
    stationary_s        REAL
);

CREATE INDEX IF NOT EXISTS idx_pit_stops_session ON pit_stops (session_id, exited_at);
