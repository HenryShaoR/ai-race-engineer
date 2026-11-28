# Le Mans Ultimate setup

Le Mans Ultimate has a built-in shared-memory export, so you don't install anything.

## 1. Turn on the export in LMU

In LMU, open **Settings > Gameplay**, turn on **Enable Plugins**, then restart LMU.

The export only exists while a session is loaded. In the main menu, AiRaceEngineer reports that the game is not running.

## 2. Point AiRaceEngineer at LMU

In `config.yaml`:

```yaml
sampler:
  game_id: lmu
  games:
    lmu:
      source: builtin
```

`builtin` is the default, so you can leave out the `games:` section.

AiRaceEngineer must run on the same PC as LMU and in the same Windows session. Run it as the same user and with the same rights as the game; if LMU runs as administrator, so must AiRaceEngineer.

## 3. Check it works

Get on track, then run:

```powershell
racing-record probe --game lmu
```

`data` (`LMU_Data`) should show as found. With the sampler running, the leaderboard, fuel and energy tools return data once the session has started.

## What you get

- **Leaderboard and gaps** for every car, from the game's own timing.
- **Flags**: local yellows per sector, full-course yellow and safety car, blue flags, red flag, and the chequered flag when the leader finishes.
- **Fuel and virtual energy.** For most cars, virtual energy runs out before fuel, so `get_fuel_status` names the limiting resource. Timed races get a laps-remaining estimate from the clock and your recent pace.
- **Tyres**: compound, wear, temperatures, pressures and brake temperatures.
- **Driver aids**: TC, ABS and motor map settings.
- **Penalties**: when a penalty is issued and when it is served. LMU does not say whether a penalty is a drive-through or a stop-and-go, so the engineer won't guess. A served penalty is reported as a stop-and-go if the car was stopped in its box, and as a drive-through otherwise.
- **Track limits**: a warning each time you reach another penalty point, with the point total at which a penalty follows.

LMU does not export penalty points for anything other than track limits, the weather forecast, or the pit menu.

## Troubleshooting

- **`LMU_Data` not found while on track.** Enable Plugins is off, or LMU was not restarted after turning it on. Game updates can reset the setting.
- **Found, but the tools say there is no data.** You are in the garage or a menu before the session starts. Drive out, or wait for the formation lap.
- **AiRaceEngineer cannot open the block.** It is running in a different Windows session or with different rights from LMU (for example LMU as administrator). Start both the same way.

## Fallback: the rF2 plugin

The [rF2 Shared Memory Map Plugin](rfactor2.md) also works in LMU. Use it only if the built-in export is unavailable; this route has not yet been verified in a live session.

```powershell
racing-install-rf2-plugin --game lmu --dll "<path to rf2_sm_tools_3.7.15.1.zip>"
```

Then set `sampler.games.lmu.source: rf2_plugin`.
