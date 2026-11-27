-- 004_lap_positions.sql: track player starting and finishing position per completed lap.

ALTER TABLE laps ADD COLUMN position_start INTEGER;
ALTER TABLE laps ADD COLUMN position_end INTEGER;
