-- Migration 003: persist voice conversation turns (transcripts, tool calls, latency).

CREATE TABLE IF NOT EXISTS conversation_turns (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER REFERENCES sessions(id) ON DELETE CASCADE,
    created_at  REAL    NOT NULL,
    lap         INTEGER,
    turn_kind   TEXT    NOT NULL,
    provider    TEXT,
    model       TEXT,
    text_in     TEXT,
    text_out    TEXT,
    tool_calls  TEXT    NOT NULL DEFAULT '[]',
    cancelled   INTEGER NOT NULL DEFAULT 0,
    latency_ms  TEXT    NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_conversation_turns_session_time
    ON conversation_turns (session_id, created_at);
