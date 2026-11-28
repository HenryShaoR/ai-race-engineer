# rFactor 2 setup

rFactor 2 does not publish telemetry by itself: it only hands live data to plugins loaded inside the game. AiRaceEngineer reads it through the **rF2 Shared Memory Map Plugin** (`rFactor2SharedMemoryMapPlugin64.dll`), a free plugin by TheIronWolf that copies the data into shared memory (`$rFactor2SMMP_*$` blocks).

Crew Chief, SimHub and most dashboards use the same plugin, so you only install it once and the apps share it. You don't need a wheel or any wheel software.

## 1. Get the DLL

Use any one of these:

- **Download it** (no other apps needed). Open the download link in the plugin's [README](https://github.com/TheIronWolfModding/rF2SharedMemoryMapPlugin#download) and save `rf2_sm_tools_<version>.zip`. The link goes to MediaFire, the author's host. You don't need to unzip it.
- **Already have Crew Chief or SimHub?** They install the plugin themselves, so it may already be in place. Skip to step 3 to check.
- **Wheel software**: some vendors include a copy. MOZA Pit House, for example, has one in `MOZA Pit House\bin\GameConfigs\rFactor 2\Plugins\`.

## 2. Install and enable it

Quit rFactor 2 first. It rewrites its plugin settings when it exits, which would undo the change.

```powershell
racing-install-rf2-plugin --dll "C:\Users\<you>\Downloads\rf2_sm_tools_3.7.15.1.zip"
```

`--dll` takes either the zip or the DLL itself. The command:

- finds rFactor 2 in your Steam libraries (use `--game-path "<folder>"` if it is elsewhere);
- copies the 64-bit DLL into `rFactor 2\Bin64\Plugins\`;
- sets the plugin to enabled in `rFactor 2\UserData\player\CustomPluginVariables.JSON`, after saving a backup next to it (`CustomPluginVariables.JSON.bak`);
- refuses to run while the game is running.

If the DLL is already in `Bin64\Plugins` (installed by Crew Chief, for example), leave out `--dll` and the command only enables it.

<details>
<summary>Doing it by hand instead</summary>

1. Copy `rFactor2SharedMemoryMapPlugin64.dll` into `<Steam>\steamapps\common\rFactor 2\Bin64\Plugins\`. Use the 64-bit file; the zip also contains a 32-bit one.
2. Start rF2 once and quit, so it adds the plugin to `UserData\player\CustomPluginVariables.JSON`.
3. With rF2 closed, set the plugin's `" Enabled"` to `1`, or add the entry if it is missing:

   ```json
     "rFactor2SharedMemoryMapPlugin64.dll":{
       " Enabled":1
     }
   ```

   Keep the leading space in `" Enabled"`. That is how rF2 spells it.

</details>

## 3. Check it works

```powershell
racing-install-rf2-plugin --check     # DLL present and enabled?
```

Then start rF2, get on track, and run:

```powershell
racing-layout-check probe --game rf2 --seconds 10
```

The `$rFactor2SMMP_Telemetry$` and `$rFactor2SMMP_Scoring$` blocks should be listed as found.

## Troubleshooting

- **Blocks not found while driving.** Run `racing-install-rf2-plugin --check`. If the entry shows as disabled, the game was probably running when you enabled it. Quit rF2 and run the installer again.
- **Another app replaced the DLL.** Crew Chief updates the plugin to the version it ships. That is fine: versions with the same first two numbers (3.7.x) keep the same memory layout.
- **Shared memory missing after a game update.** rF2 can reset plugin settings. Run `--check` and re-enable if needed.

## Le Mans Ultimate

LMU runs on the rF2 engine but has its own built-in export, so it does **not** need this plugin. Turn on **Settings > Gameplay > Enable Plugins** and restart LMU. See [le-mans-ultimate.md](le-mans-ultimate.md).

The plugin can still be installed as a fallback with `racing-install-rf2-plugin --game lmu --dll <zip>`. It goes into `Le Mans Ultimate\Plugins\`.
