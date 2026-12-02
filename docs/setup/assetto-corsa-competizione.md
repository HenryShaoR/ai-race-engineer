# Assetto Corsa Competizione setup

ACC publishes your own car through shared memory (the same block names as Assetto Corsa; no in-game setting needed). The other cars come from ACC's UDP broadcasting API, which AiRaceEngineer uses alongside shared memory. Turn that on once.

## 1. Turn on broadcasting

In `Documents\Assetto Corsa Competizione\Config\broadcasting.json` set `"updListenerPort": 9000` (0 means disabled) and keep `connectionPassword` (default `asd`). Restart ACC after changing it.

## 2. Point AiRaceEngineer at ACC

In `config.yaml`:

```yaml
sampler:
  game_id: acc   # or auto
```

Leave `sampler.games.acc.broadcast.port` and `password` at `auto` to read them from `broadcasting.json`, or set them explicitly.

AiRaceEngineer must run on the same PC as ACC, as the same user (and as administrator only if ACC is).

## 3. Check it works

While ACC is running:

```powershell
racing-record probe --game acc
```

The broadcast check should show `"registered": true`.

## What you get

- **With broadcasting**: leaderboard, gaps (from race progress; best-lap deltas outside races), driver names, cars in the pits, your own lap validity, track length and lap distance.
- **Without it**: shared memory only. ACC's shared memory does not report other cars, lap validity (`isValidLap` stays 1 even on track-limits laps), tyre wear, surface temperatures or track length, so those tools are unavailable.
- **Always**: brake bias (per-car offsets in `src/racing/sampler/games/ac/acc_brake_bias.yaml`, editable; unlisted cars report none), TC, ABS and engine map, brake pad life, rain intensity, track grip, and race-control flags including per-sector yellows.
- **Penalties** issued by race control (drive-through, stop-and-go, disqualification) are announced.
