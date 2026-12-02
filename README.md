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

Replays use the `game_id` stored in the recording, so `config.yaml` does not need to match.

With `sampler.game_id: auto` the sampler watches the running processes (Windows) and samples the first supported game it finds. A second game started meanwhile is ignored; once the detected game is closed, its session ends and the sampler looks again.

#### Assetto Corsa (`game_id: ac`)

AC publishes telemetry through Windows shared memory (`Local\acpmf_physics`, `_graphics`, `_static`), so the sampler must run on the same PC, as the same user (and elevated only if AC is). No in-game setting is needed. Set `sampler.game_id: ac`; the sampler waits until the game is running and re-opens the blocks if AC restarts. AC's shared memory has no data for other cars, lap validity, DRS/ERS or wing damage. Other cars and lap validity come from our small in-game Python app, which copies every car into an extra shared-memory block (`Local\acpmf_airaceengineer`):

1. Install it: `python -m racing.devtools.install_ac_app` (finds AC in your Steam libraries; or pass `--ac-path`).
2. Enable it once: Content Manager > Settings > Assetto Corsa > Python apps (original launcher: Options > General > UI Modules), tick **AiRaceEngineer**.
3. In a session its small window shows how many cars it writes. Check with `python -m racing.devtools.record probe --game ac` (the `cars` block should be found).

With the app the leaderboard, driver names, cars in the pits, gaps and own lap validity become available (`sampler.games.ac.app.enabled`, default true). Without it AC falls back to shared memory only and those tools are unavailable. AC's white flag is ignored: depending on the Content Manager setting it means either last lap or slow car ahead.

#### Assetto Corsa Competizione (`game_id: acc`)

ACC uses the same shared-memory block names and setup as AC (no in-game setting needed for shared memory). Penalties issued by race control (drive-through, stop-and-go, disqualification) are announced. Over shared memory ACC does not report other cars, lap validity (`isValidLap` stays 1 even on track-limits laps), tyre wear, surface temperatures or track length, so those are unavailable. It adds brake bias (per-car offsets in `src/racing/sampler/games/ac/acc_brake_bias.yaml`, editable; unlisted cars report none), TC/ABS/engine map, brake pad life, rain intensity, track grip and race-control flags (including per-sector yellows). Other cars come from ACC's UDP broadcasting API, which the sampler uses alongside shared memory:

1. In `Documents\Assetto Corsa Competizione\Config\broadcasting.json` set `"updListenerPort": 9000` (0 means disabled) and keep `connectionPassword` (default `asd`). Restart ACC after changing it.
2. Leave `sampler.games.acc.broadcast.port` / `password` at `auto` to read them from that file, or set them explicitly.
3. Check it while ACC is running: `python -m racing.devtools.record probe --game acc` should show `"registered": true`.

With broadcasting the leaderboard, gaps (from race progress; best-lap deltas outside races), driver names, cars in the pits, own lap validity, track length and lap distance become available. Without it, ACC falls back to shared memory only and those tools are unavailable.

### 2. Record & Replay Raw Telemetry

Capture live UDP packets to a binary `.rec` fixture (press `Ctrl+C` to stop):

```powershell
python -m racing.devtools.record udp --game f1 -o data/capture.rec
```

For shared-memory games, check the blocks first, then record (block sizes default to the game's struct sizes):

```powershell
python -m racing.devtools.record probe --game ac
python -m racing.devtools.record shm --game ac --duration 0 -o data/ac_capture.rec
```

For ACC, `record acc` captures shared memory and the broadcasting API into one file (until `Ctrl+C`; `--no-broadcast` for shared memory only):

```powershell
python -m racing.devtools.record acc -o data/acc_race.rec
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
python -m racing.cli.harness --replay data/capture.rec --max-ticks 500 tools --provider canonical
python -m racing.cli.harness --replay data/capture.rec --max-ticks 500 --json call get_race_summary
python -m racing.cli.harness --replay data/capture.rec --max-ticks 500 events
python -m racing.cli.harness call get_gap_to --arg target=ahead
python -m racing.cli.harness events --follow --poll-ms 100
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

### 6. Run the Voice Engineer Agent (Phase 3 V2–V5)

Runs with `config.yaml` using either `strategy: realtime` (WebSocket speech-to-speech in PTT or always-on `source: none` mode) or `strategy: turn_based` (PTT `STT -> streaming LLM with tool calling -> sentence-chunked TTS` pipeline), wiring `EventFeed` through `EventPolicy` (fixed WAV callouts, proactive LLM alerts, silent context injection, dedup/cooldown/burst throttling) and `TurnScheduler`:

```powershell
python -m racing.cli.harness agent
python -m racing.cli.harness agent --fake --duration 5
python -m racing.cli.harness --replay data/capture.rec agent --fake --duration 2
```

### 7. Web GUI

`racing-gui` serves a local web page that starts and stops the sampler and the agent, shows live telemetry, events and radio, and lists past sessions. Build the frontend once (Node 20+), then start it:

```powershell
cd gui/web; npm ci; npm run build; cd ../..
python -m racing.gui.main            # opens http://127.0.0.1:8765
```

On the Processes page pick **Live game** or **Replay a recording** (any `.rec` in `gui.recordings_dir`), then start the engineer. A replay runs with `--wall-clock` into `gui.replay_db_path`, so it stays out of your race history. To browse a recording without replaying it in real time, use **Import recording** on the Sessions page (Replays): it replays as fast as possible, dated when the recording was made, and can run while the sampler records a live race. The Engineer page's microphone meter works while the engineer is stopped too, for setting up push-to-talk. The live track map draws the circuit's real outline once you have driven a clean lap there (valid, no pit stop) in that game; until then it shows a ring. While the engineer runs, the Engineer page shows what it is saying, a microphone meter marked with the speech threshold, and what it did with each event (spoke, a fixed callout, noted silently, or dropped, and why). It also lets you type a message the engineer answers on the radio, have it read out any text in its voice ("Say this"), play any fixed callout, and stop its speech. With the engineer stopped, the callouts play on this PC's speakers instead (`racing-ptt callouts` lists them, `racing-ptt play-callout CLIP` plays one, e.g. `virtual_safety_car` or `race_start`). To work on the frontend, run `python -m racing.gui.main --dev --no-browser` and `npm run dev` in `gui/web`, then open http://localhost:5173. To watch from a tablet, phone or second PC, set `gui.host: 0.0.0.0` and `gui.allow_remote: true`, then open one of the LAN URLs the GUI prints at startup. Other devices are view only: they see the live dashboard and past sessions (laps, telemetry, events, playback), but not the radio, the configuration, the Engineer and Processes pages, or any control (starting processes, switching databases, importing or deleting sessions). Only the PC running the GUI has full access. There is no login, so anyone on the network can watch: only do this on a network you trust.

## Configuration

Copy [`config.example.yaml`](config.example.yaml) to `config.yaml`. All CLIs (`racing.sampler.main`, `racing.cli.harness`, `racing.app.agent.audio.cli`) always read and update the centralised `config.yaml` at the repository root (falling back to built-in defaults if `config.yaml` is absent). All settings (`db.*`, `sampler.*`, `voice.*`, `log_level`) come from `config.yaml` or built-in defaults with no CLI or environment variable overrides. See [`config.example.yaml`](config.example.yaml) for the full schema and all valid options:

```yaml
log_level: INFO
db:
  path: data/race_engineer.db
sampler:
  game_id: auto
  tick_hz: 20.0
  games:
    f1:
      udp:
        host: 127.0.0.1
        port: 20777
voice:
  strategy: realtime  # realtime | turn_based
  providers:
    gemini:
      api_key: null
    openai:
      api_key: null
  push_to_talk:
    source: both  # keyboard | wheel | both | none (always-on, realtime strategy only)
    key_binding: F9
  realtime:
    model: gemini-3.8-live  # derives provider (gemini-* or gpt-realtime-*)
    voice: Orus
  turn_based:
    # Level 1 (STT -> text LLM -> TTS)
    stt: { provider: gemini, model: gemini-3.5-transcribe }
    history_stt: null
    llm: { provider: gemini, model: gemini-3.8-flash-lite, accepts_audio: false, emits_audio: false }
    tts: { provider: gemini, model: gemini-3.8-flash-lite-tts, voice: Orus }
    # Or Level 2 (Audio-in LLM -> TTS, skipping primary STT; optional history_stt for logs):
    # stt: null
    # history_stt: { provider: gemini, model: gemini-3.5-transcribe }
    # llm: { provider: gemini, model: gemini-3.8-flash-lite, accepts_audio: true, emits_audio: false }
    # Or Level 3 (Audio-in, Audio-out OpenAI LLM, skipping both STT and TTS):
    # stt: null
    # history_stt: { provider: gemini, model: gemini-3.5-transcribe }
    # llm: { provider: openai, model: gpt-audio-1.5, accepts_audio: true, emits_audio: true, voice: cedar }
    # tts: null
```

### Supported Realtime / Live Models (`voice.realtime.model`)

| Provider | Models |
|---|---|
| `gemini` | `gemini-3.8-live`, `gemini-3.1-flash-live-preview` |
| `openai` | `gpt-realtime-2.1`, `gpt-realtime-2.1-mini`, `gpt-realtime-2`,`gpt-realtime-1.5` |

### Supported Turn-Based Models (STT / LLM / TTS)

#### STT (`voice.turn_based.stt` / `history_stt`)

| Provider | Models |
|---|---|
| `gemini` | `gemini-3.5-transcribe`, `gemini-3.5-transcribe-live` |
| `openai` | `gpt-transcribe`, `gpt-live-transcribe` |
| `local_whisper` | `tiny`, `base`, `small`, `medium`, `large-v3`, `large-v3-turbo` |

`local_whisper` needs `pip install -e .[local-stt]`. `tiny`/`base`/`small` run on the CPU; `medium` and larger use an NVIDIA GPU when one is available — install `.[local-stt-cuda]` for the CUDA 12 cuBLAS/cuDNN 9 libraries (otherwise they fall back to the CPU).

#### LLM (`voice.turn_based.llm`)

| Provider | Audio Capabilities | `accepts_audio` / `emits_audio` | Models |
|---|---|---|---|
| `gemini` | Audio-in / text-out | `true` / `false` | `gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-argon`, `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`, `gemini-3.1-pro`, `gemini-3-flash-preview` |
| `openai` | Text-only | `false` / `false` | `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`, `gpt-6-astra`, `gpt-6.1-sol`, `gpt-6-sol`, `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna`, `gpt-5.5`, `gpt-5.5-pro`, `gpt-5.4`, `gpt-5.4-pro`, `gpt-5.4-mini`, `gpt-5.2`, `gpt-5.2-pro` |
| `openai` | Audio-in / audio-out | `true` / `true` | `gpt-audio-1.5` |

#### TTS (`voice.turn_based.tts`)

| Provider | Models |
|---|---|
| `gemini` | `gemini-3.8-flash-tts`, `gemini-3.8-flash-lite-tts` |
| `openai` | deprecated |
| `piper` | Path to a local `.onnx` voice model |

## Project Structure

- `src/racing/common/` — Canonical telemetry models, config loader, event catalog, and SQLite schema/migrations.
- `src/racing/sampler/` — `UdpBuffer` / `ShmBuffer` / `ReplayBuffer`, `FieldMapDecoder` + F1 25/26 specs (`F1AutoDecoder`) and the AC / ACC shared-memory specs (`AcSpec`, `AccSpec`), `ContextTracker`, event rules (`FlagRule`, `FuelRule`, `TyreWearRule`, `DamageRule`, `WeatherRule`, ...), and SQLite sinks (`CurrentStateSink`, `SampleSink`, `LapSink`, `EventSink`).
- `src/racing/app/` — Phase 2 harness package (`harness/`) and CLI (`main.py`), plus Phase 3 voice agent (`agent/engineer.py`, `agent/policy.py`, `agent/scheduler.py`, `agent/prompt.py`, `agent/audio/` for global PTT, capture, playback, and fixed callouts, and `agent/voice/` including `realtime/` Gemini Live & OpenAI Realtime backends).
- `src/racing/devtools/` — CLI tools for recording (`record.py`), replaying (`replay.py`), inspecting (`inspect_db.py`), and incremental race DB simulation (`simulate_db.py`).
- `tests/` — Unit and integration tests (`test_phase0.py`, `test_phase1.py`, `test_phase2.py`, `test_phase3_v0.py`, `test_phase3_v1.py`, `test_phase3_v2.py`, `test_phase3_v3.py`, `test_phase3_v4.py`).

## Running Tests

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```
