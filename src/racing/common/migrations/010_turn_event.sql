-- Migration 010: the event a radio turn spoke about (a callout or a proactive turn), so each
-- event can be followed to what the engineer said about it.

ALTER TABLE conversation_turns ADD COLUMN event_id INTEGER;
