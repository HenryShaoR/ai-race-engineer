# AI Race Engineer

A voice race engineer for sim racing that runs on your own PC. It reads the game's live telemetry, talks to you over the radio while you drive (flags, fuel, tyres, gaps, penalties), and answers when you ask it something on push-to-talk. A local web page shows the live dashboard and your past sessions.

Supported games: **F1 25 / F1 26**, **Assetto Corsa**, **Assetto Corsa Competizione**, **rFactor 2**, **Le Mans Ultimate** and **Automobilista 2**.

## How it works

Two background processes share one SQLite database (`data/race_engineer.db`):

- the **sampler** reads the game's telemetry 20 times a second, records laps and sessions, and detects events (a yellow flag, low fuel, a penalty);
- the **engineer** turns those events into radio calls and answers your questions, using a speech model from Gemini or OpenAI.

The **GUI** (`racing-gui`) starts and stops both and shows what they see. You can also run them [without the GUI](docs/development.md#run-without-the-gui).

## What you need

- A Windows PC running the game. AiRaceEngineer must run on the same PC (shared memory, push-to-talk and audio are Windows features).
- Python 3.11 or newer.
- Node.js 20 or newer, once, to build the web page.
- An API key for **Gemini**, **OpenAI** or **OpenRouter**, which the engineer's language model uses, or a local [Ollama](https://ollama.com) server for the turn-based language model. Speech-to-text and text-to-speech can [run locally](#voice-models) instead.

## Install

From the repository folder:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[gui]"
npm --prefix gui/web ci
npm --prefix gui/web run build
Copy-Item config.example.yaml config.yaml
```

For local speech models, add an extra: `.[gui,local-voice]` (Whisper and Piper), or see [Voice models](#voice-models).

## Set up your game

With `sampler.game_id: auto` (the default) the sampler samples whichever supported game is running, and looks again once you close it. Each game needs a one-time setting:

| Game | What to do |
|---|---|
| F1 25 / F1 26 | In the game's telemetry settings, turn UDP telemetry on and send it to `127.0.0.1`, port `20777`. F1 25 and the 2026 season format are told apart automatically. |
| Assetto Corsa | Install and enable the in-game app for other cars and lap validity: [setup](docs/setup/assetto-corsa.md). |
| Assetto Corsa Competizione | Turn on the broadcasting API for other cars and lap validity: [setup](docs/setup/assetto-corsa-competizione.md). |
| rFactor 2 | Install the shared-memory plugin: [setup](docs/setup/rfactor2.md). |
| Le Mans Ultimate | Turn on **Enable Plugins**: [setup](docs/setup/le-mans-ultimate.md). |
| Automobilista 2 | Set **Shared Memory** to **Project CARS 2**: [setup](docs/setup/automobilista-2.md). |

Run AiRaceEngineer as the same Windows user as the game, and as administrator only if the game runs as administrator.

## Configure the engineer

Settings live in `config.yaml` at the repository root; [`config.example.yaml`](config.example.yaml) documents every option. You can edit them in the GUI's **Config** page too (API keys are never shown back). At minimum, set your API key and how you talk to the engineer:

```yaml
voice:
  strategy: realtime          # realtime (speech-to-speech) | turn_based (speech-to-text -> LLM -> text-to-speech)
  providers:
    gemini:
      api_key: "your-key"     # or openai: api_key
  push_to_talk:
    source: both              # keyboard | wheel | both | none (always listening; realtime only)
    key_binding: F9
  realtime:
    model: gemini-4-live    # the provider follows from the model
    voice: Orus
```

To bind a wheel button or another key, open the **Voice** tab of the GUI's **Config** page, click **Set** next to push-to-talk, then press the button.

## Race

```powershell
racing-gui
```

This opens http://127.0.0.1:8765 and, with `gui.autostart: true`, starts the sampler on the live game and the engineer. Then start a session in the game and drive.

- **Dashboard**: live standings and gaps, fuel and a pit estimate, tyres, conditions and flags, the radio, recent events, and a track map (the circuit's real outline once you have driven a clean lap there).
- **Engineer**: what the engineer is saying and what it did with each event (spoke, played a fixed callout, noted it silently, or dropped it, and why); a microphone meter for setting up push-to-talk. You can type a message for it to answer on the radio, have it read out any text, play a fixed callout, or stop its speech.
- **Processes**: start and stop the sampler and the engineer, on the live game or on a recording, and read their logs.
- **Sessions**: past sessions with laps, telemetry traces, events, the radio conversation and playback.
- **Config**: every setting, including the voice and push-to-talk.

### Watch from a tablet or another PC

Set `gui.host: 0.0.0.0` and `gui.allow_remote: true`, restart `racing-gui`, and open one of the network addresses it prints. Other devices are view only: they see the dashboard and past sessions, but not the radio, the configuration or any control. There is no login, so anyone on the network can watch: only do this on a network you trust.

## Voice models

Two ways to run the engineer's voice (`voice.strategy`):

- **`realtime`**: one speech-to-speech model over a WebSocket; lowest latency. Works with push-to-talk or always listening.
- **`turn_based`**: speech-to-text, then a language model with tool calling, then text-to-speech, each with its own provider. It works in three ways:
  1. **Text in, text out**: speech-to-text, a text LLM, then text-to-speech.
  2. **Audio in**: the LLM hears you directly, so the speech-to-text step is skipped.
  3. **Audio in and out**: the LLM also speaks, so both speech steps are skipped (OpenAI `gpt-audio-1.5`).

  [`config.example.yaml`](config.example.yaml) shows each one.

### Realtime models (`voice.realtime.model`)

| Provider | Models |
|---|---|
| `gemini` | `gemini-4-live`, `gemini-3.8-live`, `gemini-3.1-flash-live-preview` |
| `openai` | `gpt-realtime-2.1`, `gpt-realtime-2.1-mini`, `gpt-realtime-2`, `gpt-realtime-1.5` |

### Speech-to-text (`voice.turn_based.stt` / `history_stt`)

| Provider | Models |
|---|---|
| `gemini` | `gemini-3.5-transcribe`, `gemini-3.5-transcribe-live` |
| `openai` | `gpt-transcribe`, `gpt-live-transcribe` |
| `faster_whisper` | `tiny`, `base`, `small`, `medium`, `large-v3`, `large-v3-turbo` |

`faster_whisper` needs `pip install -e ".[local-stt]"`. `tiny`, `base` and `small` run on the CPU; `medium` and larger use an NVIDIA GPU when one is available. Install `.[local-stt-cuda]` for the CUDA 12 cuBLAS and cuDNN 9 libraries; without them they fall back to the CPU.

### Language model (`voice.turn_based.llm`)

| Provider | Audio | `accepts_audio` / `emits_audio` | Models |
|---|---|---|---|
| `gemini` | Audio in, text out | `true` / `false` | `gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`, `gemini-3.1-pro`, `gemini-3-flash-preview` |
| `openai` | Text only | `false` / `false` | `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`, `gpt-6-astra`, `gpt-6.1-sol`, `gpt-6-sol`, `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna`, `gpt-5.5`, `gpt-5.5-pro`, `gpt-5.4`, `gpt-5.4-pro`, `gpt-5.4-mini`, `gpt-5.2`, `gpt-5.2-pro` |
| `openai` | Audio in, audio out | `true` / `true` | `gpt-audio-1.5` |
| `ollama` | Text only | `false` / `false` | Any local model with tool calling (e.g. `qwen3:8b`); `model` is required |
| `openrouter` | Text only | `false` / `false` | Any OpenRouter model slug with tool calling (e.g. `anthropic/claude-sonnet-4`); `model` is required |

`ollama` and `openrouter` use the OpenAI-compatible Chat Completions API. Set their credentials under `voice.providers.ollama` (no key needed; `base_url` defaults to `http://localhost:11434/v1`) and `voice.providers.openrouter` (`api_key` required; `base_url` defaults to `https://openrouter.ai/api/v1`). Ollama's default context window is small, so raise `num_ctx` in a Modelfile or set the `OLLAMA_CONTEXT_LENGTH` server variable so the prompt, tools and history fit.

### Text-to-speech (`voice.turn_based.tts`)

| Provider | Models |
|---|---|
| `gemini` | `gemini-3.8-flash-tts`, `gemini-3.8-flash-lite-tts` |
| `piper` | Path to a local `.onnx` voice model (`pip install -e ".[local-tts]"`) |

## Development

Recording and replaying telemetry, the command-line tools, running without the GUI, and tests: see [docs/development.md](docs/development.md). The component map and the "Adding a game" checklist are in [docs/architecture.md](docs/architecture.md).
