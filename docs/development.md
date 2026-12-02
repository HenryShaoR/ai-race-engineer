# Development

Tools for working on AiRaceEngineer: tests, recordings, and the command-line tools behind the GUI. For how the code is organised, read [architecture.md](architecture.md); for the rules that keep it clean, [CLAUDE.md](../CLAUDE.md).

## Setup and checks

```powershell
pip install -e ".[dev,gui]"
python -m pytest -q -p no:cacheprovider          # full suite (also runs ruff and mypy when installed)
ruff check .                                     # lint: imports, bugbear, pyupgrade, function size and complexity
mypy                                             # types of the packages listed in [tool.mypy]
```

- **Golden snapshots** (`tests/golden/`) replay a synthetic session per game and dump every database row and tool output. A refactor leaves them unchanged; for a deliberate behaviour change, regenerate them with `UPDATE_GOLDEN=1 python -m pytest tests/golden` and read the diff.
- **Real recordings** are checked with `racing-golden record|check data/*.rec`. They stay on the owner's machine and are never committed.

## Record and replay telemetry

Capture live telemetry to a binary `.rec` file (`Ctrl+C` stops):

```powershell
racing-record udp --game f1 -o data/capture.rec                 # F1 (UDP)
racing-record probe --game ac                                    # shared-memory games: check the blocks first
racing-record shm --game ac --duration 0 -o data/ac_capture.rec  # then record them
racing-record acc -o data/acc_race.rec                           # ACC: shared memory + broadcasting (--no-broadcast for shared memory only)
```

Inspect a recording, or run the sampler on it instead of a live game (it uses the `game_id` stored in the recording):

```powershell
racing-replay inspect data/capture.rec
racing-replay play data/capture.rec --speed 1.0
racing-sampler --replay data/capture.rec --speed 0     # as fast as possible
```

In the GUI, the Processes page can replay any `.rec` in `gui.recordings_dir` into a separate database (`gui.replay_db_path`), and the Sessions page can import one as a past session.

## Run without the GUI

The sampler and the engineer are separate processes that share the SQLite database. Run each in its own terminal:

```powershell
racing-sampler                                        # live game, per config.yaml
racing-harness agent                                  # the voice engineer
racing-harness agent --fake --duration 5              # no microphone, speakers or API calls
racing-harness --replay data/capture.rec agent --fake --duration 2
```

## Query the harness

The harness is what the engineer's language model calls. Call its tools or follow its event feed against the live database or a recording:

```powershell
racing-harness --replay data/capture.rec --max-ticks 500 tools --provider canonical
racing-harness --replay data/capture.rec --max-ticks 500 --json call get_race_summary
racing-harness --replay data/capture.rec --max-ticks 500 events
racing-harness call get_gap_to --arg target=ahead
racing-harness events --follow --poll-ms 100
```

## Database tools

```powershell
racing-inspect-db data/race_engineer.db
racing-inspect-db data/race_engineer.db --session-id 1 --json
racing-simulate-db data/capture.db --out data/capture_simulated.db   # rebuild a captured database stage by stage
```

## Push-to-talk and audio

The GUI's Config page binds push-to-talk; the same tools run from the command line:

```powershell
racing-ptt devices                       # wheels and audio input devices
racing-ptt bind --target keyboard        # or --target wheel; saves to config.yaml
racing-ptt test --save-wav tmp/ptt_test.wav
racing-ptt callouts                      # list the fixed callouts
racing-ptt play-callout race_start       # play one on this PC's speakers
```

## Frontend

The GUI frontend lives in `gui/web` (React, Vite). For live reloading, run the backend in dev mode and the Vite dev server, then open http://localhost:5173:

```powershell
racing-gui --dev --no-browser
npm --prefix gui/web run dev
```

`npm --prefix gui/web run typecheck`, `run lint` and `test` check it; `run build` writes the bundle the backend serves.
