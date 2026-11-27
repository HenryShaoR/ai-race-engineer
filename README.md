# AI Race Engineer

Local AI race engineer for sim racing telemetry.

## Requirements

- Python `>=3.11`
- `PyYAML>=6.0` (for YAML configuration files)

## Quick Start

Run commands from the repository root with `PYTHONPATH=src` (or install the package in editable mode).

### 1. Start the Live Telemetry Sampler

By default (`f1` game ID), the sampler listens on UDP `127.0.0.1:20777`, auto-detects F1 25 (`m_packetFormat=2025`) vs F1 26 (`m_packetFormat=2026`), and writes to `data/race_engineer.db` (SQLite WAL mode):

```powershell
$env:PYTHONPATH = "src"
python -m racing.sampler.main
```

You can customize settings in `config.yaml`, or replay a recorded `.rec` file:

```powershell
python -m racing.sampler.main --replay data/f1_26_flashback.rec --speed 0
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
python -m racing.app.main call get_gap_to --arg target=ahead
python -m racing.app.main events --follow --poll-ms 100
```

Incrementally simulate a captured SQLite database from an empty DB across race stages:

```powershell
python -m racing.devtools.simulate_db data/capture.db --out data/capture_simulated.db
python -m racing.devtools.simulate_db data/capture2.db --json
```

### 5. Push-to-Talk Bind & Spike CLI (Phase 3 V0)

List detected wheels and audio input devices, bind a key or wheel button into `config.yaml`, or test clip capture:

```powershell
python -m racing.app.agent.audio.cli devices
python -m racing.app.agent.audio.cli bind --target keyboard
python -m racing.app.agent.audio.cli bind --target wheel
python -m racing.app.agent.audio.cli test --save-wav tmp/ptt_test.wav
```

### 6. Run the Realtime Voice Engineer Agent (Phase 3 V2–V4)

Runs with `config.yaml` in either push-to-talk (`source: keyboard | wheel | both`, server VAD disabled with manual turn boundaries) or always-on no-PTT mode (`source: none`, server VAD enabled), wiring `EventFeed` through `EventPolicy` (fixed WAV callouts, proactive LLM alerts, silent context injection, dedup/cooldown/burst throttling) and `TurnScheduler`:

```powershell
python -m racing.app.main agent
python -m racing.app.main agent --fake --duration 5
python -m racing.app.main --replay data/capture.rec agent --fake --duration 2
```

## Configuration

Copy [`config.example.yaml`](config.example.yaml) to `config.yaml` (gitignored). All CLIs (`racing.sampler.main`, `racing.app.main`, `racing.app.agent.audio.cli`) always read and update the centralised `config.yaml` at the repository root (falling back to built-in defaults if `config.yaml` is absent). All settings (`db.*`, `sampler.*`, `voice.*`, `log_level`) come from `config.yaml` or built-in defaults with no CLI or environment variable overrides. See [`config.example.yaml`](config.example.yaml) for the full schema and all valid options:

```yaml
log_level: INFO
db:
  path: data/race_engineer.db
sampler:
  game_id: f1
  tick_hz: 20.0
  udp_host: 127.0.0.1
  udp_port: 20777
voice:
  strategy: realtime
  push_to_talk:
    source: both  # keyboard | wheel | both | none (always-on, realtime strategy only)
    key_binding: F9
  realtime:
    model: gemini-3.8-live  # derives provider (gemini-* or gpt-realtime-*)
    gemini:
      api_key: null
      voice: Orus
    openai:
      api_key: null
      voice: null
```

## Project Structure

- `src/racing/common/` — Canonical telemetry models, config loader, event catalog, and SQLite schema/migrations.
- `src/racing/sampler/` — `UdpBuffer` / `ReplayBuffer`, `FieldMapDecoder` + F1 25/26 specs (`F1AutoDecoder`), `ContextTracker`, event rules (`FlagRule`, `FuelRule`), and SQLite sinks (`CurrentStateSink`, `SampleSink`, `LapSink`, `EventSink`).
- `src/racing/app/` — Phase 2 harness package (`harness/`) and CLI (`main.py`), plus Phase 3 voice agent (`agent/engineer.py`, `agent/policy.py`, `agent/scheduler.py`, `agent/prompt.py`, `agent/audio/` for global PTT, capture, playback, and fixed callouts, and `agent/voice/` including `realtime/` Gemini Live & OpenAI Realtime backends).
- `src/racing/devtools/` — CLI tools for recording (`record.py`), replaying (`replay.py`), inspecting (`inspect_db.py`), and incremental race DB simulation (`simulate_db.py`).
- `tests/` — Unit and integration tests (`test_phase0.py`, `test_phase1.py`, `test_phase2.py`, `test_phase3_v0.py`, `test_phase3_v1.py`, `test_phase3_v2.py`, `test_phase3_v3.py`, `test_phase3_v4.py`).

## Running Tests

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```
