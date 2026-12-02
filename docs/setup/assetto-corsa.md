# Assetto Corsa setup

Assetto Corsa publishes telemetry through shared memory (`Local\acpmf_physics`, `_graphics`, `_static`). No in-game setting is needed for that, but it only describes your own car. For the other cars (leaderboard, gaps, names, cars in the pits) and your lap validity, install the small AiRaceEngineer in-game app, which copies every car into an extra shared-memory block (`Local\acpmf_airaceengineer`).

## 1. Install the in-game app

```powershell
python -m racing.devtools.install_ac_app
```

It finds AC in your Steam libraries; pass `--ac-path "<folder>"` if it is elsewhere.

## 2. Enable it once

In Content Manager open **Settings > Assetto Corsa > Python apps** (original launcher: **Options > General > UI Modules**) and tick **AiRaceEngineer**. In a session its small window shows how many cars it writes.

## 3. Point AiRaceEngineer at AC

In `config.yaml`:

```yaml
sampler:
  game_id: ac   # or auto
```

AiRaceEngineer must run on the same PC as AC, as the same user (and as administrator only if AC is). The sampler waits until the game is running and re-opens the blocks if AC restarts.

## 4. Check it works

Get on track, then run:

```powershell
racing-record probe --game ac
```

The `cars` block should show as found.

## What you get

- **With the app** (`sampler.games.ac.app.enabled`, on by default): leaderboard, driver names, cars in the pits, gaps and your own lap validity.
- **Without it**: shared memory only, so those tools are unavailable.
- AC's shared memory has no DRS/ERS or wing damage data.
- AC's white flag is ignored: depending on the Content Manager setting it means either last lap or slow car ahead.
