# Automobilista 2 setup

Automobilista 2 publishes telemetry through shared memory, using the Project CARS 2 format. You don't install anything, but one game setting has to be on.

## 1. Turn on shared memory in AMS2

In AMS2, open **Options > System**, set **Shared Memory** to **Project CARS 2**, and apply. "Project CARS" or other options will not work.

Game updates can reset this setting, so check it again after an update.

## 2. Point AiRaceEngineer at AMS2

In `config.yaml`:

```yaml
sampler:
  game_id: ams2
```

AiRaceEngineer must run on the same PC as AMS2 and in the same Windows session. Run it as the same user and with the same rights as the game; if AMS2 runs as administrator, so must AiRaceEngineer.

## 3. Check it works

Get on track, then run:

```powershell
racing-record probe --game ams2
```

`data` (`$pcars2$`) should show as found. AiRaceEngineer reads shared-memory version 14. If the game reports another version, the sampler logs an error and decodes nothing rather than reading wrong values.

## What you get

- **Leaderboard** for every car: positions, laps, last and best laps, cars in the pits. AMS2 does not report gaps between rivals, so the gaps are estimated from track position.
- **Flags**: yellow, double yellow, blue, final-lap white, black-and-white warning, black-orange (damage), black, red, chequered. Full-course cautions are reported as a safety car, and the formation lap as formation.
- **Penalties**: black-and-white flag warnings (for cutting the track or driving standards), drive-through or stop-and-go when issued and when served in the pit lane, and disqualification.
- **Fuel, tyres and car settings**: fuel and capacity, tyre wear, temperatures, pressures and compound, brake temperatures, brake bias, TC and ABS settings, pit limiter, DRS where the car has it.
- **Lap validity** for your laps.

AMS2 does not report per-sector flags, so yellow-flag callouts can't say which sector the incident is in.

## Troubleshooting

- **`$pcars2$` not found while on track.** Shared Memory is not set to Project CARS 2, or an update reset it.
- **Found, but the tools say there is no data.** You are in the menus or watching a replay; data is only read while driving or paused in a session.
- **"version N, expected 14" in the log.** The game's shared-memory format changed. Check the header in the game's `Support\SharedMemory` folder.
