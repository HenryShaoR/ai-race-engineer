# AI Race Engineer

Local AI race engineer for sim racing telemetry.

## Requirements

- Python `>=3.11`
- `PyYAML>=6.0` (only required if loading YAML config files; TOML configs use Python's built-in `tomllib`)

## Quick Start

Run commands from the repository root with `PYTHONPATH=src` (or install the package in editable mode).

### 1. Start the Live Telemetry Sampler

By default, `--game f1` listens on UDP `127.0.0.1:20777`, auto-detects F1 25 (`m_packetFormat=2025`) vs F1 26 (`m_packetFormat=2026`), and writes to `data/race_engineer.db` (SQLite WAL mode):

```powershell
$env:PYTHONPATH = "src"
python -m racing.sampler.main --game f1
```

You can also target a specific spec (`f1_25` or `f1_26`) or replay a recorded `.rec` file:

```powershell
python -m racing.sampler.main --game f1 --replay data/f1_26_flashback.rec --db data/replay.db --speed 0
```

### 2. Record & Replay Raw Telemetry

Capture live UDP packets to a binary `.rec` fixture (press `Ctrl+C` to stop):

```powershell
python -m racing.devtools.record udp --game f1 -o data/capture.rec
```

Inspect or replay a `.rec` file:

```powershell
python -m racing.devtools.replay inspect data/capture.rec
python -m racing.devtools.replay play data/capture.rec --speed 1.0
```

### 3. Inspect the SQLite Database

```powershell
python -m racing.devtools.inspect_db data/race_engineer.db
python -m racing.devtools.inspect_db data/race_engineer.db --session-id 1 --json
```

### 4. Query the Phase 2 Harness CLI

List capability-filtered tools, call semantic tools, or stream filtered events against a live DB or `.rec` replay:

```powershell
python -m racing.app.main --replay data/capture.rec --max-ticks 500 tools --provider canonical
python -m racing.app.main --replay data/capture.rec --max-ticks 500 --json call get_race_summary
python -m racing.app.main --replay data/capture.rec --max-ticks 500 events
python -m racing.app.main --db data/race_engineer.db call get_gap_to --arg target=ahead
python -m racing.app.main --db data/race_engineer.db events --follow --poll-ms 100
```

Incrementally simulate a captured SQLite database from an empty DB across race stages:

```powershell
python -m racing.devtools.simulate_db data/capture.db --out data/capture_simulated.db
python -m racing.devtools.simulate_db data/capture2.db --json
```

## Configuration

The sampler accepts `--config <path.toml|yaml>` and environment variable overrides:

- `RACING_GAME_ID` (default: `f1`)
- `RACING_DB_PATH` (default: `data/race_engineer.db`)
- `RACING_UDP_HOST` (default: `127.0.0.1`)
- `RACING_UDP_PORT` (default: `20777`)
- `RACING_TICK_HZ` (default: `20.0`)
- `RACING_LOG_LEVEL` (default: `INFO`)

## Project Structure

- `src/racing/common/` — Canonical telemetry models, config loader, event catalog, and SQLite schema/migrations.
- `src/racing/sampler/` — `UdpBuffer` / `ReplayBuffer`, `FieldMapDecoder` + F1 25/26 specs (`F1AutoDecoder`), `ContextTracker`, event rules (`FlagRule`, `FuelRule`), and SQLite sinks (`CurrentStateSink`, `SampleSink`, `LapSink`, `EventSink`).
- `src/racing/app/` — Phase 2 harness package (`repositories/`, `services/`, `tools/`, `subscriptions/`, `ToolRegistry`, `EventFeed`, `Harness` / `LocalHarness`) and CLI (`main.py`).
- `src/racing/devtools/` — CLI tools for recording (`record.py`), replaying (`replay.py`), inspecting (`inspect_db.py`), and incremental race DB simulation (`simulate_db.py`).
- `tests/` — Unit and integration tests (`test_phase0.py`, `test_phase1.py`, `test_phase2.py`).

## Running Tests

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```
