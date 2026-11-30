-- Migration 008: where the player's car was (metres, the game's own horizontal axes), so the GUI
-- can draw the track's real outline from a clean lap.

ALTER TABLE traces ADD COLUMN world_x REAL;
ALTER TABLE traces ADD COLUMN world_z REAL;
