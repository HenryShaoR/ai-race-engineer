# Architecture

Two processes share one SQLite database:

```
sampler: TelemetryBuffer -> GameDecoder -> CanonicalFrame -> ContextTracker -> sinks (and event rules) -> SQLite
app:     SQLite -> harness (repositories -> services -> tools, event feed) -> agent (policy, scheduler, voice backend)
```

Only `racing/sampler/games/` (one package per game family) knows any game's data layout; `racing/sampler/decoders/` is the framework they build on. Everything after the decoder works on the canonical model in `racing/common/canonical.py`. `tests/test_architecture.py` enforces the layering:

- buffers do not import decoders;
- the sampler and the app do not import each other; CLIs that wire both together live in `racing/cli/`;
- the agent imports only `racing.app.harness`;
- the GUI (`racing/gui/`, a third process) starts the sampler and agent only as subprocesses (`python -m ...`) and reads the database through `racing.app.harness`; it imports neither process, nor `racing.cli` or devtools, and nothing imports it;
- game ids are compared only in game modules, the registry, `common/games.py` and devtools;
- no object reads another object's `_private` attributes (in `src/` or in tests, directly or through `getattr`), no module imports another module's private names, and no test module imports another (shared helpers live in `tests/support/`).

Every process calls `common/process.install_graceful_shutdown()` first: a supervisor stops a child with Ctrl+Break, which then raises `KeyboardInterrupt` so the session is closed and the heartbeat says `stopped`. A replay started with `--wall-clock` (the default at `--speed > 0`) shifts the recording's timestamps to the current time, so a live agent can follow it.

`ruff check .` (also run by `tests/test_lint.py`) limits functions in `src/` to complexity 12 and 50 statements, with no `noqa` exceptions; `src/racing/devtools/` is exempt (research tools run by hand). It also runs bugbear (`B`) and pyupgrade (`UP`); `integrations/` is exempt from `UP` (the AC app runs on AC's embedded Python 3.3). `mypy` (also run by `tests/test_lint.py`) type-checks the packages listed in `[tool.mypy]` (`common/` and `app/harness/`); add a package there once it is clean.

## Sampler

| Part | Where | Role |
|---|---|---|
| `GameSpec` | `sampler/game_spec.py` | One game: builds its decoder and live buffer. `ShmGameSpec` adds `block_specs()`. |
| `TransportExtension` | `sampler/game_spec.py` | An optional second source: our AC app, ACC's UDP broadcasting. When it is enabled in config, it supplies the combined buffer and the decoder that also reads it. |
| Registry | `sampler/registry.py` | `GAME_SPECS`, by game id. |
| Buffers | `sampler/buffers/` | UDP, shared memory (`ShmBuffer` with one `Consistency` strategy per block, plus an optional `WriteGuard`), replay and composite. `SlotStore` holds the latest slot per channel. |
| `FieldMapDecoder` | `sampler/decoders/field_map.py` | Decodes changed channels through the field map, then runs the overrides. `prepare()` parses the snapshot once into the game's view, and `derive_events()` adds events derived from state changes. |
| `FrameOverride` | `sampler/decoders/overrides.py` | Logic a field map cannot express. An override declares its trigger `channels` and the fields it `provides`; capabilities and freshness follow from that. |
| Components | `sampler/decoders/components/` | `GameClock` (F1 flashbacks), `SessionUidTracker` (session ids for games that have none), `LapValidity` (the player's per-lap verdicts; `LapValidityLatch` for games that flag the lap, `AcLapValidity` for AC) and `PenaltyTracker` with `penalty_issued`/`penalty_served` (one payload shape for player penalties; its `PenaltyCategory` / `PenaltyKind` vocabulary lives in `common/events/penalties.py`, which the app reads too). |
| `SessionStore` | `sampler/session_store.py` | Maps frames to `sessions` rows; heartbeat. Merging a placeholder session also moves the app's conversation and subscription rows (the one cross-process write, see IMPLEMENTATION_PLAN.md section 6). |
| `ContextTracker` | `sampler/context.py` | Per-tick facts computed once: lap change, final lap, pit entry and exit, rewind. |
| Rules | `sampler/rules/` | `EventRule.observe()` resets on a new session, handles a rewind, then evaluates. `NativeEventRule` maps decoder events; `RaceFinishFilter` holds `race_finished` back until the player's finish. |
| Sinks | `sampler/sinks/` | Persistence only. |

## Adding a game

1. **Package**: a family package `sampler/games/<family>/` with a ctypes `structs.py`, checked against the game's header with `racing-layout-check`.
2. **Spec**: a `ShmGameSpec` (or `GameSpec` for UDP) dataclass with `game_id`, `block_specs()` (name, size and the `Consistency` strategy the game supports), `build_field_map()` and `build_decoder()`.
3. **Decoder**: subclass `FieldMapDecoder`. Override `prepare()` to parse the snapshot once into a view (and to drop data the game marks invalid), and `derive_events()` for penalties or other state-change events. Extractors read the view through `view_field`.
4. **Overrides**: one small `FrameOverride` per concern (session uid, flags, standings, timing). Use `SessionUidTracker` for the session id, `StandingsTracker` and `SplineGapTracker` for other cars, and `common/units.py` for unit conversions.
5. **Native codes**: report discrete events as `NativeCode` members. Never invent game-specific codes for the rules. Build player penalties with `penalty_issued`/`penalty_served`, and diff penalty state with a `PenaltyTracker` subclass.
6. **Register** the spec in `GAME_SPECS`, and add a `GameRules` entry in `common/games.py` for the app (prompt, refuelling, tyre cliff).
7. **Tests**: `tests/sampler/decoders/test_game_spec_contract.py` covers the new spec automatically. Add a synthetic recording writer in `tests/support/<game>.py`, decoder tests in `tests/sampler/games/`, and a golden scenario in `tests/golden/test_golden.py`.
8. **Recording**: `racing-record shm --game <id>` takes its blocks from the spec, and `racing-golden record|check` guards real recordings.

## App

- **Harness**: `HarnessServices` builds every service once. Services extend `TelemetryService`, whose `_read()` is the shared "active session, field supported, data received" guard (`capability` is a field name, or a test over the capabilities such as "any tyre field"). The fuel, tyre and gap services return typed results (`FuelStatus`, `TyreStatus`, `Leaderboard`, `GapReading`) that other services and the race summary read by attribute; each turns into a `ToolResult` only at the tool boundary (`to_tool_result()`). `build_default_registry(services)` creates the tools.
- **Agent**: `RaceEngineerAgent` talks to the `VoiceBackend` interface only: `start`, `driver_turn`, `event_turn`, `set_system_prompt`, `prewarm`, `maybe_resync` and `model_identity`. It talks to `PushToTalk` through `add_listener`. `EventPolicy.decide` runs, in order: expiry and duplicates, `_quiet`, `_throttled`, `_spoken`.
- **Voice backends**: `RealtimeBackend` owns the WebSocket session (open, receive loop, reconnect and resync); its `RealtimeTurns` collects the turn in flight from server frames, runs tool calls through `ToolExecutor` and completes the turn. Provider subclasses (OpenAI, Gemini) only map messages. The turn-based `VoicePipeline` runs each turn as a `_TurnRun`: transcribe, think with the tool loop, and synthesize. Its HTTP providers share `BaseAiohttpClient` (a `Vendor` names the config key, error label and auth header); the LLM clients stream through `_SseLLMClient`, and the Ollama and OpenRouter clients are text-only subclasses of the OpenAI client that only change the vendor and base URL.

## GUI

- **Roles** (`gui/access.py`): the PC running the GUI (a loopback address) is the `Role.HOST` and may do everything; every other device is a `Role.VIEWER` and sees live and past telemetry only. `AccessPolicy` decides the role per request (`FixedRole` in tests), and `access_middleware` refuses a viewer any `/api/` or `/ws` handler not marked `@viewer_allowed`, so a new route is host-only until it is opened on purpose. Viewers never get the controls, the configuration, the radio (conversation, timeline turns, the Radio card), the engineer's state, process logs or file paths: `/api/status` and the WebSocket hello drop them, and the WebSocket keeps only the `state` and `events` topics. The frontend reads the role from `/api/status` (`useIsHost()`) and hides what a viewer can't use; the server is what enforces it. Every `/api/` and `/ws` call must also name this PC in its `Host` header (an IP address, `localhost`, or the PC's own name, `GuiSettings.host_names`) and come from the GUI's own origin: together they refuse cross-site requests and DNS rebinding, where a site reaches `127.0.0.1` under its own domain.

## Config

`common/config.py`: every section is a dataclass. `from_mapping` loads it from YAML through its type hints, rejects unknown keys and calls `validate()`. Settings for one game live under `sampler.games.<id>`.
