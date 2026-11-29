-- Migration 007: commands for the running agent (typed messages, test callouts), queued by the GUI.
-- The GUI inserts rows; the agent runs them and records the outcome.

CREATE TABLE IF NOT EXISTS agent_commands (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    REAL    NOT NULL,
    kind          TEXT    NOT NULL,
    payload       TEXT    NOT NULL DEFAULT '{}',
    status        TEXT    NOT NULL DEFAULT 'pending',  -- pending, running, done, failed, expired
    result        TEXT,
    completed_at  REAL
);

CREATE INDEX IF NOT EXISTS idx_agent_commands_status
    ON agent_commands (status, id);
