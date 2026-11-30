-- Migration 009: the steering input in the 10 Hz trace (-100 full left to 100 full right).

ALTER TABLE traces ADD COLUMN steer_pct REAL;
