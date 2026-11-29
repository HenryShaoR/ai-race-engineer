-- Migration 006: what the engineer decided about each event, and what it is doing right now.

CREATE TABLE IF NOT EXISTS agent_decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER REFERENCES sessions(id) ON DELETE CASCADE,
    event_id    INTEGER,
    event_type  TEXT    NOT NULL,
    lap         INTEGER,
    created_at  REAL    NOT NULL,
    action      TEXT    NOT NULL,
    reason      TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_decisions_session
    ON agent_decisions (session_id, id);

-- One row: the running agent's latest status (scheduler, push-to-talk, policy counters).
CREATE TABLE IF NOT EXISTS agent_status (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    updated_at  REAL    NOT NULL,
    payload     TEXT    NOT NULL
);
