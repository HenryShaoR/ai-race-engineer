-- Migration 002: add simulation game_time_s columns for flashback/rewind truncation.

ALTER TABLE laps ADD COLUMN completed_game_time_s REAL;
ALTER TABLE samples ADD COLUMN game_time_s REAL;
ALTER TABLE events ADD COLUMN game_time_s REAL;

CREATE INDEX IF NOT EXISTS idx_laps_session_game_time ON laps (session_id, completed_game_time_s);
CREATE INDEX IF NOT EXISTS idx_samples_session_game_time ON samples (session_id, game_time_s);
CREATE INDEX IF NOT EXISTS idx_events_session_game_time ON events (session_id, game_time_s);
