# CLAUDE.md

A local AI race engineer for sim racing. Two processes share one SQLite database:

```
sampler: TelemetryBuffer -> GameDecoder -> CanonicalFrame -> ContextTracker -> sinks + event rules -> SQLite
app:     SQLite -> harness (repositories -> services -> tools, event feed) -> agent (policy, scheduler, voice backend)
```

Read `docs/architecture.md` before changing structure. It has the component map and the "Adding a game" checklist. This file covers the rules that keep the design clean.

## Commands

```bash
pip install -e ".[dev]"                          # once per environment (aiohttp, pytest, ruff, mypy)
python -m pytest -q -p no:cacheprovider          # full suite, ~40 s
ruff check .                                     # imports, unused names, bugbear, pyupgrade, function size and complexity
mypy                                             # types of common/ and app/harness/ (see [tool.mypy])
UPDATE_GOLDEN=1 python -m pytest tests/golden    # regenerate golden snapshots (behaviour changes only)
```

- **Golden snapshots** (`tests/golden/`): each one replays a synthetic session per game and dumps every DB row and tool output. A refactor must leave them unchanged. For a deliberate behaviour change, regenerate them and read the diff: it must contain only what the change intends.
- **Real recordings:** `racing-golden record|check data/*.rec` guards them. They live only on the owner's Windows machine.
- **Commit message:** list what the owner should expect in that check.

## Layering (enforced by `tests/test_architecture.py`)

- **Game knowledge lives only in game code.** Game layouts, struct offsets and game ids belong only in:
  - `sampler/games/<family>/`;
  - `sampler/registry.py`;
  - `common/games.py` (app-side `GameRules`: prompt, refuelling, tyre cliff);
  - `devtools/`.
- **No `if game_id == ...`** anywhere else. Give the spec or `GameRules` a property instead. Examples: `rules_for(game).tyre_wear_cliff_pct`, each AC-family spec's `CarDamageScale`, `session.ruleset`.
- **Everything after the decoder** reads only the canonical model (`common/canonical.py`) and game-neutral `NativeCode`s.
- **The sampler and the app never import each other.** Code that wires both together goes in `racing/cli/`.
- **The agent imports only `racing.app.harness`.** Buffers and the decoder framework (`sampler/decoders/`) never import `sampler/games/`.
- **Cross-process writes:** each process writes only its own tables. The one exception is the sampler's placeholder-session merge (`session_store.py`, IMPLEMENTATION_PLAN.md §6). Don't add another.

## Design rules

- **One owner per fact.** Before adding a constant, formula or table, search for an existing owner and reuse it:

  | Fact | Owner |
  |---|---|
  | Units and conversions | `common/units.py` |
  | Laps remaining | `common/race_math.py` |
  | Event metadata (priority, TTL, response, mutability, required fields, what an all-clear clears, optional events, once-per-lap flags, what happens after the finish, what a flashback can repeat) | `common/events/catalog.py` |
  | Upsert SQL (`upsert()` builds them from a column list) | `common/db.py` |
  | Penalty vocabulary (`PenaltyCategory`, `PenaltyKind`) | `common/events/penalties.py` |
  | Gemini schema rules | `common/gemini_schema.py` |
  | Shared-memory block names and sizes | the spec's `block_specs()` |

  Callouts, policy sets and subscription defaults are *derived* from the catalog. Never list event types by hand.
- **Extend through the existing extension points, not conditionals:**
  - `GameSpec` / `ShmGameSpec` and `TransportExtension` (`sampler/game_spec.py`);
  - `FrameOverride` (declares `channels` and `provides`, so capabilities and freshness follow);
  - `FieldMapDecoder.prepare()` / `derive_events()`;
  - the decoder components (`SessionUidTracker`, `LapValidity`, `PenaltyTracker`, `GameClock`);
  - `EventRule`, with `evaluate`, `reset` and `on_rewind`;
  - `TelemetryService._read()` for every harness service;
  - the `Tool` subclasses;
  - the `VoiceBackend` interface;
  - the per-event registries (`_PROMPTS` in `voice/events.py`, `_active_detectors` in `subscriptions/service.py`).
- **Talk through public interfaces.** Never read or write another object's `_private` attribute (also not through `getattr`), in `src/` or in tests, and never import a private name from another module. A helper another module needs gets a public name. If you need it, add a method or property, or let the test inject the collaborator. `tests/test_architecture.py` enforces this.
- **GUI routes are host-only by default.** Mark a handler `@viewer_allowed` (`gui/access.py`) only when it shows telemetry: no controls, config, radio, logs or paths. See "GUI" in `docs/architecture.md`.
- **Small units.** ruff limits functions to complexity 12 and 50 statements (devtools are exempt). Split long functions into named helpers, one per step or per section of a result. Never silence them with `# noqa: C901` / `PLR0915`.
- **Typed data:**
  - frozen dataclasses for values;
  - `StrEnum`s (`EventType`, `NativeCode`, `PenaltyCategory`, `PenaltyKind`, `Response`) instead of string literals;
  - named records instead of tuple indexes (see `games/f1/records.py`).
- **Per-session state resets itself.** A rule's `reset()` runs on every new session and `on_rewind()` on an F1 flashback. A tracker baselines the first state of a session instead of announcing it.
- **No backward compatibility.** There is one user, always on the latest version. Rename freely: config keys, module paths, DB columns, payload keys. Leave no aliases, shims, deprecated keys or re-exports. Update `config.example.yaml`, the README and the docs in the same change.

## Recipes

- **New game:** follow "Adding a game" in `docs/architecture.md`. `tests/sampler/decoders/test_game_spec_contract.py` then checks the spec automatically.
- **New canonical field:**
  1. Add it to the dataclass in `common/canonical.py`. `CANONICAL_FIELDS` and the capabilities derive from it.
  2. Map it in each game's field map or override. Games that don't map it report it as unavailable automatically.
- **New event type:**
  1. Add an `EventType` member and an `EventTypeSpec` in `common/events/catalog.py`.
  2. Add a rule in `sampler/rules/` that emits it with `EmittedEvent.from_catalog`, and register the rule in `default_sinks()` (`sampler/sampler.py`).
  3. If it is an LLM event, add a prompt to `_PROMPTS` (`voice/events.py`). If it is a callout, add a phrase to `DEFAULT_CALLOUT_PHRASES` (`audio/callouts.py`). If it is subscribable, add an "already active" detector to `_active_detectors`.
  4. Add tests in `tests/sampler/rules/` with `tests/support/rules.py` (`frame`, `RuleDriver`).
- **New harness tool:**
  1. Add a service method on a `TelemetryService` subclass that starts with `self._read(...)`. When another service reads its result, return a frozen dataclass with `to_tool_result()` (see `FuelStatus`) and serialise it only in the tool-facing method.
  2. Add a `Tool` subclass in `harness/tools/` with `name`, `description`, `params_schema` and `required_fields`.
  3. Register it in `build_default_registry()`. If it is a new service, add it to `HarnessServices.build()`.
  4. Add it to `_TOOL_CALLS` in `devtools/golden.py` if it only reads.
- **New config setting:**
  1. Add a field on the section dataclass in `common/config.py`. `from_mapping` reads it through the type hints; check values in `validate()`.
  2. Game-specific settings go under `sampler.games.<id>`.
  3. Document the setting in `config.example.yaml`.

## Tests

- **Layout:** tests are grouped by component under `tests/sampler/…` and `tests/app/…`. Shared builders and fakes live in `tests/support/`, not in test files, and test files don't import each other.
- **Golden scenarios:** every game has one in `tests/golden/test_golden.py`. Add one for a new game or a new kind of session.
- **What to test:** behaviour through public interfaces. Each new rule, override and component gets its own unit tests.

## Working conventions

- **Branches and commits:** small commits, one concern each, with the suite green after every commit. Keep refactors and behaviour changes in separate commits. Use prefixes such as `refactor(scope):`, `fix(scope):` and `feat(scope):`.
- **Real-machine features:** the code runs on Windows against live games (shared memory, UDP, audio, PTT). What a container can't exercise (live games, audio, WebSockets) is checked by the owner on Windows. Say so when a change needs it.
- **Docs:** keep `docs/architecture.md`, the README and IMPLEMENTATION_PLAN.md's layout section in step with structural changes.
