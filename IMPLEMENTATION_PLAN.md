# AI Race Engineer for Sim Racing: Implementation Plan

## 1. Goal and scope

A local Windows application that ingests live telemetry from racing sims, keeps a normalised record of the race, and lets a voice-enabled LLM act as a race engineer. The driver talks to it mid-race via push-to-talk, and it proactively reports events such as yellow flags, safety cars and the chequered flag.

**Target games for the first prototype**: F1 25/26, Assetto Corsa, Assetto Corsa Competizione (ACC), Assetto Corsa EVO, Le Mans Ultimate (LMU), rFactor 2 and Automobilista 2 (AMS2). More games later.

**In scope**: a push-to-talk voice agent behind a `VoiceBackend` interface (realtime session first, turn-based pipeline as an extension) using function calling against a local tool layer.

**Out of scope**: an MCP server and third-party agents (Claude Code, Codex, and so on). Claude Code's voice feature is dictation only, and Codex's voice conversation goes through an extra model hop and offers no way to push your own live events into it, so neither suits live race radio. The tool layer stays protocol-agnostic, so an MCP wrapper could be added later for text-based practice or post-race analysis.

## 2. Design principles

1. **LLM as strategist, not spotter.** LLM round trips take seconds. Time-critical callouts (flags, damage, low fuel) are deterministic code with pre-written audio. The LLM handles judgment calls (pit windows, tyre strategy, pace).
2. **Capture everything, filter at presentation.** The sampler records all data and all events. The app decides what is worth saying.
3. **Game-specific code lives in one place.** Only the sampler knows about packet layouts and struct offsets. Everything downstream is game-agnostic and reads a canonical schema from the database.
4. **Missing data is explicit.** Every canonical field has provenance (`native`, `derived`, `unavailable`). Tools return "unavailable" with a reason, never a silent null.
5. **The database is the bus.** The two processes communicate through SQLite. There is no request/response IPC.

## 3. Key decisions and alternatives rejected

| Decision | Choice | Why |
|---|---|---|
| Process model | Two processes: **sampler** and **app** (LLM, audio, harness) | Isolates 60 Hz collection from audio and LLM work (GIL jitter), and lets the app restart without losing samples |
| Third process for the harness | Not now. Keep the harness a separate package inside the app behind a narrow interface | Harness work is millisecond-scale. A third process would reintroduce real-time IPC, especially for events |
| Store | SQLite in WAL mode | No server, ships with Python, concurrent reader and writer. Redis has no official Windows build and is memory-first |
| Per-game variation | Source buffer plus decoder (per game), everything else shared | Avoids duplicating history, lap and persistence logic per game |
| Sampler structure | One decoded `CanonicalFrame` per tick, fanned out to n small sinks | n + m classes instead of n × m, and the raw buffer is read once per tick |
| Event delivery | Sampler writes all events to a table. App polls and filters through subscriptions | Durable, replayable, no lost messages, and the sampler never knows the agent exists |
| Agent integration | Push-to-talk voice agent behind a `VoiceBackend` interface, realtime first, turn-based as an extension | Lowest conversational latency and native audio-in/audio-out with tool calling via `RealtimeBackend`; `TurnBasedBackend` (plus `STT` / `LLMClient` / `TTS` abstractions) remains pluggable behind the same `VoiceBackend` interface for lower cost, owned history, or custom pipelines |
| Voice input | Push-to-talk (keyboard hotkey and wheel button) instead of always-on open microphone | Avoids voice activity detection false triggers from engine and game noise, echo cancellation issues, and turn-taking ambiguity; button press is an explicit barge-in signal |
| MCP and third-party agents | Not building | See scope |
| Per-game repositories | Rejected | Would duplicate storage logic per game |
| One big sink | Rejected | Different cadences and state per table make it a tangle of timers and flags |

## 4. Architecture overview

```
┌────────────────────────── SAMPLER PROCESS ──────────────────────────┐
│ TelemetryBuffer ─> GameDecoder ─> CanonicalFrame ─> Sinks ──┐       │
│ (UDP / shared mem /     (per game)                           │       │
│  replay)                                                     v       │
└──────────────────────────────────────────────────  one transaction per tick
                                                               │
                                                   ┌───────────▼───────────┐
                                                   │ SQLite (WAL)          │
                                                   │ sampler-owned tables  │
                                                   │ app-owned tables      │
                                                   └───────────▲───────────┘
┌────────────────────────── APP PROCESS ─────────────────────────────┐
│ Harness (package)                                      │             │
│   Repositories ─> Services ─> Tools ─> ToolRegistry    │             │
│   EventFeed (poll + subscription filter)  ─────────────┘             │
│        │  narrow interface: call(), list_tools(), poll_events()      │
│ Agent (package)                                                      │
│   PushToTalk / EventPolicy ─> RaceEngineerAgent ─> TurnScheduler ─> VoiceBackend ─> AudioIO │
└──────────────────────────────────────────────────────────────────────┘
```

The agent package imports nothing from the harness except the `Harness` interface. If the harness ever needs to become its own process, you write an RPC adapter behind that interface and nothing else changes.

## 5. Sampler process

### 5.1 Pipeline

```
TelemetryBuffer (per game) -> GameDecoder (per game) -> CanonicalFrame -> Sinks (per table, game-agnostic)
```

- **TelemetryBuffer** (one per transport): returns a raw snapshot of the current data plus a queue of discrete native events.
  - `UdpBuffer`: a listener thread writes the latest packet per packet type into slots (immutable bytes swapped by reference, so reads never tear). Each slot carries a timestamp and sequence number. One-shot packets (for example F1's chequered flag event) go into an event queue, not a slot, because a slot would overwrite them. In-process memory is enough. OS shared memory is only needed if the collector later becomes a separate process or a C/C++ helper.
  - `ShmBuffer`: wraps the game's Windows shared-memory blocks (see 5.3 and 5.5).
  - `ReplayBuffer`: streams a recorded session at real speed. This makes replay a drop-in source, so the rest of the sampler is unchanged.
  - `CompositeBuffer`: merges several buffers for games that offer more than one transport (for example ACC's shared memory plus its UDP broadcasting API). It combines their slots and event queues, so the decoder and sinks do not change.
- **GameDecoder**: turns one raw snapshot into one `CanonicalFrame` containing all domains (session, standings, own car, fuel, tyres, weather, flags, native events), with a timestamp per domain and provenance per field.
- **Sinks**: each takes a `CanonicalFrame` and knows nothing about games.
- **Sampler**: one generic loop.

```python
class Sampler:
    def tick(self):
        raw = self.buffer.snapshot()
        frame = self.decoder.decode(raw)
        ctx = self.context.update(frame)      # shared derived facts, computed once
        batch = WriteBatch()
        for sink in self.sinks:
            try:
                sink.on_frame(frame, ctx, batch)
            except Exception:
                log_and_continue()             # one bad sink must never stop sampling
        self.db.commit(batch)                  # one transaction per tick
```

```mermaid
classDiagram
direction TB
class TelemetryBuffer {
  <<abstract>>
  snapshot() RawSnapshot
  drain_events() list~RawEvent~
}
class UdpBuffer {
  port
}
class ShmBuffer {
  map_names
}
class ReplayBuffer {
  recording
}
class CompositeBuffer {
  buffers
}
class GameDecoder {
  <<abstract>>
  game_id
  decode(raw) CanonicalFrame
}
class FieldMapDecoder {
  field_map
  overrides
}
class CanonicalFrame {
  session
  standings
  own_car
  weather
  flags
  native_events
  freshness
  provenance
}
class FrameContext {
  prev_frame
  lap_changed
  session_changed
  pit_entry_exit
}
class Sink {
  <<abstract>>
  on_frame(frame, ctx, batch)
}
class Sampler {
  tick()
}
class GameRegistry {
  detect() GameProfile
}
TelemetryBuffer <|-- UdpBuffer
TelemetryBuffer <|-- ShmBuffer
TelemetryBuffer <|-- ReplayBuffer
TelemetryBuffer <|-- CompositeBuffer
CompositeBuffer o-- TelemetryBuffer : merges
GameDecoder <|-- FieldMapDecoder
Sink <|-- CurrentStateSink
Sink <|-- SampleSink
Sink <|-- LapSink
Sink <|-- EventSink
Sampler --> TelemetryBuffer : reads
Sampler --> GameDecoder : decodes with
Sampler o-- Sink
Sampler --> FrameContext : updates
GameDecoder ..> CanonicalFrame : produces
Sink ..> CanonicalFrame : reads
GameRegistry ..> Sampler : builds
```

### 5.2 Decoders: data, not code

The per-game mapping (offsets, units, scales) is the one thing that cannot be shared, so make it data:

- A per-game **field map**: `canonical_field -> (block or packet, struct field or offset, type, unit conversion)`. One generic `FieldMapDecoder` reads the map and fills the frame. Custom functions handle only the odd cases (derived fields, encoded flags).
- **Capabilities fall out automatically**: a field in the map is `native`, a field missing from it is `unavailable` (or later derived by services). No hand-maintained capability list.
- **Shared definitions**: AC and ACC share struct definitions and part of their maps.
- **Multi-source games**: for games that offer both shared memory and UDP (ACC), a field map entry also names its source (for example `shm.physics` or `udp.realtime_car`). Shared memory is the default for anything about the player's own car (no network setup, no packet loss, richer data). UDP supplies what shared memory lacks, mainly other cars (standings, opponent timing), the entry list and discrete events (accidents, penalties, lap completions), and it is the only option for a remote machine.
- **One authority per concept**: each canonical field has one primary source, and blending the same fact from both is allowed only as an explicit fallback. For example, take lap completion from a single source (probably UDP's lap-completed event, since it covers all cars) so `LapSink` and `EventSink` cannot disagree by a frame. The two transports run on different clocks, so per-domain freshness matters most here.
- **Capabilities reflect the combination**: if an optional transport is not set up (ACC's broadcasting API must be enabled in the game's configuration), the fields that depend on it become `unavailable`, tools and events filter accordingly, and the startup check tells the user how to enable it.
- **Incremental decode**: only re-decode a block or slot whose sequence number changed since the last tick, and reuse previous values for the rest.
- **Boundary rule**: the decoder translates and normalises only. It never decides when a lap ended or whether to emit an event. No game-specific fields reach sinks: a value without a canonical field is not decoded.

`GameRegistry` picks the `(buffer, field map)` pair at startup by explicit setting or by auto-detection (running game process, which shared-memory map exists, packets arriving on the F1 port).

### 5.3 Reading shared memory safely

With shared memory the game writes field by field with no lock, so a reader can occasionally see a half-updated block. Individual aligned values do not tear on x86, but fields can disagree with each other (a new lap number with an old lap time). UDP does not have this problem, since each datagram is complete. Its issues are lost or reordered packets.

1. **Copy, then parse**: bulk-copy the block into a local buffer (for example `ctypes.Structure.from_buffer_copy`) and read from the copy.
2. **Use the game's markers** (checked against live probes in Phase 5):
   - **rFactor 2 plugin**: each block starts with `mVersionUpdateBegin` / `mVersionUpdateEnd`. Accept a copy only when they match and are unchanged after it; about 0.3% of telemetry copies fail.
   - **LMU's built-in `LMU_Data`**: has no counter. The game guards writes with a separate lock mapping (`LMU_SharedMemoryLockData`, {waiters, busy}). Read `busy` before and after the copy without taking the lock, and compare contents to detect new data. The lock was busy on 0.3-0.7% of reads.
   - **AMS2**: `mSequenceNumber` is a seqlock, odd while writing.
   - **AC and ACC**: a packet ID counter, useful for skipping duplicates and a before/after check.

   EVO is still to be confirmed.
3. **No atomic snapshot across blocks.** AC and ACC split data into blocks updated at different rates, and F1's UDP packets arrive at different rates. Timestamp each domain, and line up F1 packets with the frame identifier in the packet header, as far as I know. The same applies across transports for games that offer both (ACC's shared memory and UDP broadcast), which run on different clocks.
4. **Sanity checks**: lap number never decreases within a session, fuel never increases outside the pits, values within physical ranges.
5. **Debounce in `EventSink`**: require a condition in two or more consecutive valid samples before emitting, so one bad read cannot trigger a callout.
6. **Smooth derived metrics** over a lap or window.

### 5.4 Sinks

One small class per table. Sinks own their cadence and state, and they never read the raw buffer.

| Sink | Writes | Cadence |
|---|---|---|
| `CurrentStateSink` | Upserts latest state per domain | Every tick (10-20 Hz, not 60) |
| `SampleSink` | Downsampled history | 1-2 Hz or per sector |
| `LapSink` | A row per completed lap (keeps the previous frame) | On lap change |
| `EventSink` | Rule-derived events plus native events passed through | Immediately |

- **`FrameContext`** holds facts computed once per tick (previous frame, lap changed, session changed, pit entry or exit) so sinks never re-detect and disagree.
- **`WriteBatch`**: sinks append write operations instead of executing them. The sampler commits the batch in one transaction per tick, so readers never see `current_state` updated without the matching `laps` row. If disk writes ever block, hand the batch to a writer thread through a queue.
- **Event rules** (`EventRule` subclasses such as `FlagRule`, `FuelRule`) live inside `EventSink`. Threshold events (low fuel) are emitted at fixed preset levels (for example 5, 3, 2, 1 laps).

### 5.5 Finding and opening shared-memory blocks

There is no address to discover. Each game publishes its blocks under fixed, documented names in the Windows named file-mapping namespace. The collector opens a block by name, maps a read-only view, and copies from it. The names below come from community libraries and docs, so confirm them against each game's official documentation and keep them in the game's profile config.

| Game | Block names | Notes |
|---|---|---|
| Assetto Corsa, ACC | `Local\acpmf_physics`, `Local\acpmf_graphics`, `Local\acpmf_static` | AC, ACC and AC Rally share these names, so the struct layout you apply decides the game. ACC also offers a UDP broadcasting API that must be enabled in the game's configuration |
| AC EVO | `Local\acevo_pmf_physics`, `..._graphics`, `..._static` | Recent libraries use these. One compatibility project lists the old acpmf names for EVO, so `GameRegistry` should try the EVO names first and fall back |
| LMU | `LMU_Data` (one block of about 325 KB: generic, paths, scoring, telemetry), plus the lock `LMU_SharedMemoryLockData` | Built in. Needs Settings > Gameplay > Enable Plugins and a restart. The structs are rFactor 2's with LMU fields in the expansion bytes. The rF2 plugin blocks remain a fallback (`sampler.games.lmu.source: rf2_plugin`) |
| rFactor 2 | `$rFactor2SMMP_Telemetry$`, `$rFactor2SMMP_Scoring$`, `$rFactor2SMMP_Rules$`, `$rFactor2SMMP_Extended$` | Needs the community `rFactor2SharedMemoryMapPlugin64.dll`, installed with `racing-install-rf2-plugin`. Each block has an 8-byte version header |
| AMS2 | `$pcars2$` (20,700 bytes, Project CARS 2 layout version 14) | Needs Options > System > Shared Memory = "Project CARS 2"; game updates can reset it. The demo works the same as the full game |

Games publish blocks only while running, so opening can fail until the game starts. `GameRegistry` auto-detection simply tries each candidate name, and "not found" means "game not running", not an error. Each block has a version or counter field (for example AC-style `packetId`) that the buffer uses to detect new data and a stalled or restarted game, and to check the interface version against the expected struct layout.

**Why naive access segfaults, and the rules that prevent it**

1. **Set `argtypes` and `restype` on every kernel32 function.** ctypes defaults to a 32-bit `int` return, which truncates 64-bit handles and pointers and crashes on the next read. `MapViewOfFile` must return `c_void_p`.
2. **Validate the real mapping size before reading.** A struct larger than the mapping (a game update changed the layout, or the wrong game's struct was applied) reads out of bounds and crashes the interpreter. Python's `mmap(-1, size, tagname=...)` shortcut, as far as I know, trusts the size you pass, so use the Win32 calls directly and check with `VirtualQuery` (which returns a page-rounded size, still a safe upper bound).
3. **Copy first, then parse.** Bulk-copy the bytes out of the view and parse the copy. Never keep pointers into the view after unmapping.
4. **Map read-only** (`FILE_MAP_READ`). The collector never writes to the game's memory.
5. **Check struct packing against the official header.** Wrong packing gives garbage values (and garbage array or string fields can look like a crash). AC EVO's structs are plain C layout with no packing pragma. Some other SDKs use explicit 4-byte packing (`_pack_ = 4` in ctypes). Existing libraries are good references for field order and sizes.
6. **Handle restarts.** A handle to a mapping from a closed game stays valid but stops updating. Detect a stalled counter and re-open.
7. **Run in the same Windows session as the game**, as a normal user (not a service). `Local\` names are per login session, and if the game runs elevated the collector may need to as well.
8. **Use `faulthandler.enable()` in development** so a hard crash prints the Python stack.

```python
import ctypes
from ctypes import wintypes

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
FILE_MAP_READ = 0x0004

class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wintypes.DWORD), ("PartitionId", wintypes.WORD),
                ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD),
                ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD)]

k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
k32.OpenFileMappingW.restype  = wintypes.HANDLE
k32.MapViewOfFile.argtypes    = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.DWORD, ctypes.c_size_t]
k32.MapViewOfFile.restype     = ctypes.c_void_p        # not the default int
k32.VirtualQuery.argtypes     = [ctypes.c_void_p, ctypes.POINTER(MEMORY_BASIC_INFORMATION),
                                 ctypes.c_size_t]
k32.VirtualQuery.restype      = ctypes.c_size_t
k32.UnmapViewOfFile.argtypes  = [ctypes.c_void_p]
k32.CloseHandle.argtypes      = [wintypes.HANDLE]

class SharedBlock:
    def __init__(self, name, struct_type):
        self.struct_type = struct_type
        self.handle = k32.OpenFileMappingW(FILE_MAP_READ, False, name)
        if not self.handle:
            raise FileNotFoundError(name)              # game not running (yet)
        self.view = k32.MapViewOfFile(self.handle, FILE_MAP_READ, 0, 0, 0)  # 0 = whole object
        if not self.view:
            k32.CloseHandle(self.handle)
            raise OSError(ctypes.get_last_error())
        mbi = MEMORY_BASIC_INFORMATION()
        k32.VirtualQuery(self.view, ctypes.byref(mbi), ctypes.sizeof(mbi))
        if mbi.RegionSize < ctypes.sizeof(struct_type):
            self.close()
            raise ValueError(f"{name}: mapping smaller than expected struct")

    def snapshot(self):
        raw = ctypes.string_at(self.view, ctypes.sizeof(self.struct_type))  # one bulk copy
        return self.struct_type.from_buffer_copy(raw)

    def close(self):
        k32.UnmapViewOfFile(self.view)
        k32.CloseHandle(self.handle)
```

This helper lives in `buffers/win32_mapping.py`. `ShmBuffer` wraps one `SharedBlock` per named block and applies the consistency checks from 5.3.

## 6. Database

SQLite, WAL mode, `synchronous=NORMAL`, and a `busy_timeout` on every connection.

**Ownership**: each process is the sole writer of its own tables. SQLite allows one writer at a time even in WAL mode, so keep app writes tiny, or put app-owned tables in a separate SQLite file to avoid contention with the 10-20 Hz sampler.

**The one exception: placeholder merge.** When frames arrive before the game reports a session uid (for example after a sampler restart mid-race), the sampler writes them to a placeholder session. If the uid then turns out to be a stored session, `SessionStore._merge_placeholder_into` moves the placeholder's rows into it and deletes the placeholder, including the app's `conversation_turns`, `agent_decisions` and `subscriptions` rows written in those few seconds (a radio exchange, a mute). Leaving them would orphan or cascade-delete them; having the app re-key its own rows would need cross-process coordination for a window of seconds. The merge runs in one transaction.

| Table | Owner | Notes |
|---|---|---|
| `sessions` | Sampler | `game_id`, track, session type, start and end, **capabilities** (JSON) |
| `current_state` | Sampler | One upserted JSON row per domain, with `updated_at` and sequence number |
| `laps` | Sampler | Lap time, sectors, compound, fuel at start and end, validity |
| `samples` | Sampler | Downsampled history |
| `traces` | Sampler | 10 Hz driving trace (pedals, steering, speed, ERS, status bits, world position) for lap comparison and the track map |
| `events` | Sampler | `id` (auto-increment), `session_id`, `type`, `priority`, `lap`, `created_at`, `valid_until`, `dedupe_key`, `payload` (JSON) |
| `heartbeat` | Sampler | Timestamp, game, status |
| `subscriptions` | App | `session_id`, `event_type`, `params`, `muted_until_lap` |
| `settings` | App | Preferences |
| `agent_decisions` | App | What the agent did with each event (action, reason), for the GUI's engineer view |
| `agent_status` | App | One row: the running agent's scheduler, push-to-talk and policy counters |
| `agent_commands` | GUI queues, App runs | Typed messages and test callouts; the agent records each outcome |

- Raw telemetry does not go row by row into SQLite. Raw capture for replay goes to files (a binary log or Parquet), written by the dev tooling.
- Model sessions explicitly (practice, qualifying, race). They have different semantics, and sessions restart and disconnect.
- **Staleness**: every read carries its age. The heartbeat lets the app say "I've lost telemetry" instead of speaking from stale data.
- Events carry `valid_until` so a stale event (a yellow flag that cleared 20 s ago) is dropped, not spoken. Clear events are paired with their start events.

## 7. App process

### 7.1 Harness package (game-agnostic)

```mermaid
classDiagram
direction TB
class Harness {
  <<interface>>
  call(name, args) ToolResult
  list_tools() list
  poll_events() list~Event~
}
class Tool {
  <<abstract>>
  name
  description
  params_schema
  required_fields
  execute(args) ToolResult
}
class ToolResult {
  available bool
  data
  reason
  data_age
}
class ToolRegistry {
  register(tool)
  for_session(capabilities) list~Tool~
  as_function_defs(provider) list
}
class EventFeed {
  cursor
  poll() list~Event~
}
class SubscriptionService {
  catalog()
  subscribe(type)
  unsubscribe(type)
  mute_for(type, laps)
  is_wanted(event) bool
}
class RaceRepository {
  <<abstract>>
  current(domain)
  laps(n)
  events_since(cursor)
  capabilities()
}
class SubscriptionRepository {
  <<abstract>>
}
Tool <|-- TyreStatusTool
Tool <|-- FuelTool
Tool <|-- LeaderboardTool
Tool <|-- GapTool
Tool <|-- RaceSummaryTool
Tool <|-- SubscriptionTools
Tool --> ToolResult : returns
Harness --> ToolRegistry
Harness --> EventFeed
ToolRegistry o-- Tool
ToolRegistry ..> RaceRepository : capabilities
TyreStatusTool --> TyreService
FuelTool --> FuelService
GapTool --> GapService
RaceSummaryTool --> RaceSummaryService
SubscriptionTools --> SubscriptionService
FuelService --> RaceRepository
TyreService --> RaceRepository
GapService --> RaceRepository
RaceSummaryService --> RaceRepository
EventFeed --> RaceRepository
EventFeed --> SubscriptionService
SubscriptionService --> SubscriptionRepository
RaceRepository <|-- SqliteRaceRepository
SubscriptionRepository <|-- SqliteSubscriptionRepository
```

Layering, in Spring terms: tools are controllers, services hold derived metrics (fuel per lap, tyre wear rate, gaps, pit window, summary), repositories are plain database access, and `ToolRegistry` is the handler mapping. A tool never touches a repository directly, so logic like "fuel per lap" lives in one place.

- **One repository implementation.** Repositories read the canonical schema, so they contain no game knowledge. Capabilities come from `sessions.capabilities`.
- **Tools register per session** based on capabilities (a tool is only offered if the fields it needs exist). If a tool runs but data is missing, it returns `available=false` with a `reason`.
- **Tools are semantic and compact**: "tyre status with trend and estimated laps remaining", not telemetry dumps. Always include units, the lap or time the data refers to, and the data age.
- **Core tools**: `get_race_summary`, `get_tyre_status`, `get_fuel_status`, `get_leaderboard`, `get_gap_to`, `get_capabilities`, `get_recent_events`, plus the subscription tools below.
- The registry generates function-calling definitions per provider from one source of truth, so tools never know which LLM calls them.

### 7.2 Events and subscriptions

- The **sampler writes every event, always**. The **app filters**.
- `EventFeed` polls `events WHERE id > cursor` every 50-100 ms (cheap in WAL mode), starts from the current max ID on launch so it never replays old events, filters through `SubscriptionService`, and hands survivors to the agent through `Harness.poll_events()`.
- An optional wake-up signal (localhost UDP datagram or named pipe, carrying only "new event, id N") can reduce latency later. Because it only notifies and the data stays in the DB, a lost signal is caught by the next poll. Add it only if measurement shows a need.
- **Subscription tools** the agent can call:
  - `get_event_types()`: the catalog, each entry with a description, whether it is subscribed, and whether the current game supports it
  - `subscribe(event_type)`, `unsubscribe(event_type)`
  - `mute_for(event_type, laps)`: "be quiet about yellows for five laps"
  - `get_recent_events(n, types?)`: queries the events table regardless of subscriptions, so the agent can answer "what happened in the last two laps?"
- **Catalog and presets** are defined in code and config: event types with description, default state, `mutable` flag and required capabilities, plus default subscription presets per session type (race, qualifying, practice) loaded when a session has none.
- **Mandatory events** (red flag, race finished, telemetry lost) are not unsubscribable.
- Subscribing affects only future events. If a state is currently active (yellow flag out), the tool response says so.
- Subscriptions persist in the DB, so they survive restarts and reconnects, and the compaction and resync summaries list them.
- The prompt tells the model to change subscriptions only when the driver asks.

### 7.3 Agent package

```mermaid
classDiagram
direction TB
class RaceEngineerAgent {
  run()
  on_driver_clip(audio)
  on_event(event)
}
class PushToTalk {
  <<abstract>>
  on_press()
  on_release(audio)
}
class TurnScheduler {
  submit(turn, priority)
  cancel_current()
}
class VoiceBackend {
  <<abstract>>
  start(tools, system_prompt)
  driver_turn(audio_clip)
  event_turn(event, respond)
  cancel()
  stop()
}
class TurnBasedBackend {
  pipeline
  history
  pending_context
}
class RealtimeBackend {
  session
  resync_session()
}
class VoicePipeline {
  run_turn(turn)
}
class STT {
  <<abstract>>
  transcribe(audio) str
}
class LLMClient {
  <<abstract>>
  accepts_audio
  emits_audio
  stream(messages, tools) chunks
}
class TTS {
  <<abstract>>
  synthesize(text_stream) frames
}
class AudioIO {
  capture()
  play(frame)
  play_clip(clip)
  stop()
}
class Harness {
  <<interface>>
}
class EventPolicy {
  decide(event) Action
}
VoiceBackend <|-- TurnBasedBackend
VoiceBackend <|-- RealtimeBackend
TurnBasedBackend --> VoicePipeline
VoicePipeline --> STT
VoicePipeline --> LLMClient
VoicePipeline --> TTS
VoicePipeline --> AudioIO
RealtimeBackend --> AudioIO
RaceEngineerAgent --> PushToTalk
RaceEngineerAgent --> TurnScheduler
RaceEngineerAgent --> VoiceBackend
RaceEngineerAgent --> EventPolicy
RaceEngineerAgent --> AudioIO : owns
RaceEngineerAgent --> Harness : tools and events
TurnScheduler --> VoiceBackend : dispatches turns
TurnScheduler --> AudioIO : fixed callouts
TurnBasedBackend --> Harness : tool calls
RealtimeBackend --> Harness : tool calls
```

`RaceEngineerAgent` owns `PushToTalk`, `TurnScheduler`, `VoiceBackend`, `EventPolicy` and `AudioIO`. One process owns all audio output (the app), so fixed callouts and model speech never talk over each other, and interruptions and ducking work.

#### `VoiceBackend` interface and strategies

The agent core talks only to `VoiceBackend` (`start(tools, system_prompt)`, `driver_turn(audio_clip)`, `event_turn(event, respond)`, `cancel()`, `stop()`).

| | `RealtimeBackend` (build first) | `TurnBasedBackend` (extension) |
|---|---|---|
| Conversation history | Owned by the provider session | Owned by the app (message list) |
| Tool loop | Provider emits tool calls, the app executes them via `Harness.call` and returns results | App runs it: call LLM, execute tool calls via `Harness.call`, call LLM again |
| `event_turn(respond=True)` | Inject a context item and request a response | Append the event as a message and run a turn |
| `event_turn(respond=False)` | Inject a context item without requesting a response | Add to `pending_context`, prepended to the next driver turn |
| `cancel()` | Cancel the provider's current response, flush the player | Cancel the pipeline's tasks, flush the player |
| Session limits | Duration caps, so `resync_session()` re-seeds a new session with a compact race summary, current subscriptions and recent events | None |
| Push-to-talk | Requires turning off automatic voice activity detection and marking turn boundaries manually. **Verify against provider docs early in V2** | Natural: a clip is a turn |

Note: `resync_session()` applies only to `RealtimeBackend`.

#### Turn-based pipeline extension (`Turn` and `VoicePipeline`)

Kept as an extension behind the same `VoiceBackend` interface (preserving the `STT`, `LLMClient`, and `TTS` abstract base classes). The three turn-based configurations are **configurations of one pipeline, not subclasses**, selected via `LLMClient.accepts_audio` and `emits_audio` and validated at startup (for example, STT must be present if the LLM cannot accept audio, and TTS must be present if the LLM cannot emit audio):

```python
@dataclass
class Turn:
    audio_in: bytes | None = None
    text_in: str | None = None
    text_out: str | None = None
    audio_out: bytes | None = None

class VoicePipeline:
    def __init__(self, stt, llm, tts, player):   # stt and tts may be None
        ...
    async def run_turn(self, turn: Turn):         # the template method
        turn = await self.transcribe(turn)        # skipped if stt is None
        async for chunk in self.think(turn):      # yields TextDelta | AudioFrame; tool loop lives here
            async for frame in self.synthesize(chunk):   # passes AudioFrame through; synthesizes TextDelta
                self.player.play(frame)
```

| Level | `transcribe` | `think` | `synthesize` |
|---|---|---|---|
| 1. STT, text LLM, TTS | STT fills `text_in` | text LLM yields `TextDelta` | TTS synthesizes `TextDelta` to audio frames |
| 2. Audio-in LLM, TTS | skipped (LLM reads `audio_in`) | audio-capable LLM yields `TextDelta` | TTS synthesizes `TextDelta` to audio frames |
| 3. Audio-in, audio-out LLM | skipped | audio LLM yields `AudioFrame` (and captures `text_out`) | passes `AudioFrame` through unchanged |

- **Union output and pass-through**: `think` yields `TextDelta | AudioFrame` and hosts the shared tool-call loop (`Harness.call`). `synthesize` passes `AudioFrame` items through unchanged and only runs TTS on `TextDelta` chunks grouped by a sentence chunker so stages stream and overlap (first-sentence latency rather than whole-answer latency).
- **Level 3 transcript capture**: when the LLM emits audio directly (`emits_audio=True`), the assistant text transcript must still be captured (from the provider's output transcription or text deltas) into `turn.text_out` and saved into conversation history.
- **Unverified provider capabilities (verify against current docs before building)**: audio-input request APIs (for example Gemini standard request API audio-in with text-out, separate Gemini TTS models, OpenAI `gpt-audio` WAV `input_audio` streaming) and provider TTS model retirement schedules (one tracker reports OpenAI TTS models scheduled to shut down on January 6, 2027) must be verified against current provider documentation.

#### `EventPolicy`, concurrency, priority and callouts

- `EventPolicy.decide()` returns one of four actions (plus throttling, dedup, and `valid_until` checks):
  1. **Speak fixed**: scheduled through `TurnScheduler` and played via `AudioIO` (pre-written audio or fast local TTS, bypassing `VoiceBackend` and the LLM).
  2. **Inject and respond**: calls `VoiceBackend.event_turn(event, respond=True)`.
  3. **Inject silently**: calls `VoiceBackend.event_turn(event, respond=False)`.
  4. **Drop**: noise or stale.
- **`TurnScheduler` priority and cancellation**: runs one spoken item at a time with priorities: driver turn (highest) > fixed callouts > proactive LLM turns, using a single cancellation token per turn to tear down all active stages.
- **Fixed callouts in `TurnScheduler`**: routing fixed callouts through `TurnScheduler` keeps priority rules in one place. A fixed callout always preempts an active or queued proactive LLM turn.
- **`critical` flag on callouts**:
  - Critical callouts (`critical=True`) may interrupt an active driver answer; non-critical callouts (`critical=False`) wait for the driver answer to finish.
  - While push-to-talk is held, non-critical callouts are queued, and critical callouts play a short alert tone instead of speaking over the driver and also queue the full spoken callout to play after button release unless its event's `valid_until` has passed.
- **Button preemption and re-queueing**: pressing push-to-talk preempts active speech (`VoiceBackend.cancel()`, flushes playback, clears queued proactive LLM turns). If a button press cancels a fixed callout, re-queue that callout only if its event's `valid_until` has not passed. Proactive LLM turns wait until audio output is idle and are dropped if `valid_until` passes while waiting.

#### Push-to-talk and clip capture

- `PushToTalk` supports `source: keyboard | wheel | both`:
  - `key_binding`: global keyboard hotkey (must work as a fallback even when the wheel is disconnected).
  - `wheel_device`: GUID or name substring (because Windows device indices change across reboots), paired with `wheel_button` (button index).
  - **Bind helper**: a small CLI/startup mode that captures the next pressed wheel button or key and writes the config.
- **Clip bounds, pre-roll and tail pad**:
  - Bounded clip length (`min_clip_ms` to ignore accidental taps, `max_clip_ms` cap).
  - `tail_pad_ms` (default about 150 ms): keep recording briefly after button release so the last syllable is not cut off.
  - `pre_roll_ms` (default about 150 ms): prepend audio captured just before the press using a short local ring buffer from an already-open mic stream. **This pre-roll buffer stays strictly in local memory, is continuously overwritten and discarded unless the push-to-talk button is pressed, and is never sent anywhere.**
- Capture mono PCM and resample at the `AudioIO` boundary (for example, Gemini Live uses 16 kHz 16-bit LE PCM in and 24 kHz 16-bit PCM out).

#### History, context, compaction and configuration

- **App-owned history**: `TurnBasedBackend` keeps a fixed system prompt and tool definitions at the front (for provider caching) plus a rolling window of turns.
- **Audio-input history (STT skipped, Levels 2 and 3)**: send `audio_in` **only on the current turn**. Older user turns in history must store a transcript, never raw audio bytes. Obtain that transcript from the provider's input transcription if available; otherwise run the local `history_stt` configured in `config.yaml` (`voice.turn_based.history_stt`) (allowed to be `null` when the LLM provider returns input transcription) in parallel purely for history and logs. Raw clips may optionally be kept on disk for debugging only.
- **Compaction**: when history exceeds a budget, replace older turns with a short summary and refresh a compact race summary (`RaceSummaryService` shape: position, fuel, tyres, strategy, recent events, current subscriptions).
- **`pending_context`**: events injected silently (`event_turn(respond=False)`) are buffered with a size cap and expiry, then prepended to the next driver turn.
- **Prompt rules**: keep the system prompt short and radio-style; the model must call tools for current numbers rather than trusting earlier turns, and report `available=false` or stale `data_age` honestly instead of guessing.

```yaml
voice:
  strategy: realtime            # or turn_based (extension)
  push_to_talk:
    source: both                # keyboard | wheel | both
    key_binding: "F9"           # fallback when wheel is disconnected
    wheel_device: "<GUID or name substring>"
    wheel_button: 14
    min_clip_ms: 300
    max_clip_ms: 15000
    pre_roll_ms: 150
    tail_pad_ms: 150
  realtime:
    provider: openai            # or gemini
    model: "<model name>"
  turn_based:
    stt:         { provider: faster_whisper }      # or null for audio-in LLMs
    history_stt: { provider: faster_whisper, model: "<model name>" }  # local transcription for history/logs only; null if LLM returns input transcription
    llm:         { provider: gemini, model: "<model name>", accepts_audio: false, emits_audio: false }
    tts:         { provider: piper }              # or null when the LLM emits audio
  audio:
    input_device: default
    output_device: default
    duck_game_audio: false
```

## 8. Multi-game handling

1. The canonical model is designed around the questions a race engineer asks (sessions, drivers, laps, stints, car state, conditions, flags), not around any one game's layout.
2. Each decoder's field map defines what is `native`. Services fill in `derived` fields: fuel per lap from fuel-level deltas, gaps from lap distance plus timing, tyre wear rate from per-lap changes.
3. Capabilities are stored per session. The tool registry and the event catalog both filter on them.
4. Do not over-abstract up front. Build one game end to end, add a second, then revise the canonical model based on what breaks.

**Transports**: F1 25/26 uses UDP with a documented packet spec. Assetto Corsa, ACC, LMU and AC EVO expose telemetry through Windows shared memory, so the sampler must run on the same machine as those games. ACC additionally offers a UDP broadcasting API (other cars, entry list, discrete events), combined with its shared memory through `CompositeBuffer`. LMU has a built-in shared-memory API, with the rFactor 2 plugin route as a fallback. rFactor 2 needs the community shared-memory plugin, and AMS2 needs a game setting. EVO is early access, so verify its telemetry and block names before committing. Some games need a setting or plugin enabled to expose data, so document per-game setup and detect failure at startup with a clear message.

## 9. Language and tooling

Python is the default. It handles Windows named shared memory directly (`mmap` with a tag name, plus `ctypes.Structure` for struct layouts) and has good realtime and audio libraries. Plain constructor injection with abstract base classes or `Protocol`s is enough, with no DI framework.

C/C++ helpers are optional and should be added only if profiling shows a need. Likely candidates are high-resolution polling timers (Python's `time.sleep` has coarse resolution on Windows by default) or a hot decode path. Decoding a few KB at 60 Hz is normally trivial in Python. If a helper is needed, expose it through `ctypes` or `pybind11` behind `TelemetryBuffer` so nothing else changes.

## 10. Phased plan

### Phase 0: Foundations
- Python project, config, logging, shared `common` package (canonical models, event catalog, DB schema and migrations).
- Record tool (capture raw UDP packets or memory snapshots from real sessions) and `ReplayBuffer`. This gives you fixtures and lets you develop without launching a game.

### Phase 1: Sampler with F1 (UDP)
- `UdpBuffer`, F1 field map, `FieldMapDecoder`, `CanonicalFrame`.
- `Sampler`, `FrameContext`, `WriteBatch`, and the four sinks, with SQLite schema.
- A small CLI to inspect the DB, and run end to end against a replay.

### Phase 2: Harness
- Repositories, services, tools, registry, `EventFeed`, `SubscriptionService`, and the `Harness` interface.
- A CLI harness that calls tools against replayed data.

### Phase 3: Voice agent
- **V0, push-to-talk spike**: prove that a keyboard hotkey and a wheel button can be read while the game is focused, verify the bind helper and device-by-name/GUID matching (plus keyboard fallback with the wheel disconnected), and record a clean clip with `pre_roll_ms` and `tail_pad_ms`.
- **V1, audio I/O, abstract interfaces and fake backend**: `AudioIO`, the `VoiceBackend` abstract interface (keeping the `STT`, `LLMClient`, and `TTS` abstract base classes in place for the turn-based extension), and a fake `VoiceBackend` so the full agent turn loop runs offline without network calls.
- **V2, realtime LLM backend (`RealtimeBackend`)**: implement `RealtimeBackend` for one provider (OpenAI Realtime or Gemini Live) wired to `AudioIO` and the harness tool loop (`Harness.call`), including manual push-to-talk turn-boundary control (VAD disabled) and `resync_session()` for session duration limits. Measure end-to-end latency.
- **V3, scheduler, fixed callouts and barge-in**: `TurnScheduler` priorities (driver turn > fixed callouts > proactive LLM turns, including `critical` flag behavior and alert tone while PTT is held), cancellation token, button preempts speech (`VoiceBackend.cancel()`, flush playback) and re-queues unexpired callouts.
- **V4, events**: connect `EventFeed` and `EventPolicy`: fixed callouts, `event_turn` with and without response, and session resync summaries (`RaceSummaryService`, active subscriptions, recent events).
- **V5, turn-based extension (`TurnBasedBackend` & `VoicePipeline`)**: implement `TurnBasedBackend` behind the same `VoiceBackend` interface using `VoicePipeline` (`STT`, `LLMClient`, `TTS` abstractions), sentence-chunked streaming TTS, `pending_context`, and history compaction (Level 1 STT → text LLM → TTS, plus optional Levels 2–3 audio-in/audio-out variants with `TextDelta | AudioFrame` pass-through and transcript-only history).
- Run against a replayed race before testing live.

### Phase 4: Second game (shared memory)
- `ShmBuffer` with the safe-open helper (5.5) and the consistency checks (5.3), plus one field map (ACC or LMU). If ACC, add its UDP broadcast through `CompositeBuffer` and verify the one-authority-per-field rule.
- Revise the canonical model based on what breaks, and verify tools and events degrade correctly when fields are missing.
- Profile the polling loop. Add a C/C++ helper only if timing or decode speed is a measured problem.

### Phase 5: Remaining games (done, except EVO)
AC was delivered with ACC in Phase 4. Phase 5 added rFactor 2, LMU and AMS2, each checked against the game's own header and live probes. Per-game setup guides are in `docs/setup/`.

- **Step 0, layouts**: `racing-layout-check` extracts struct layouts from installed headers with libclang. It keeps facts only: the headers are copyrighted or GPL and are never committed. It also probes live mappings, recording a timeline of watched fields plus snapshots under `data/layouts/` (gitignored).
- **Step 1, `ShmBuffer`**: version-block checks (rF2), read-only lock guard (LMU), and re-open for stalled content-compared blocks.
- **Step 2, rF2 family**:
  - `Rf2FamilySpec` decodes scoring and telemetry, joined on `mID`. Standings use native gaps.
  - `LmuSpec` extends it with virtual energy, TC/ABS/motor map, track-limit points and LMU's pit-state numbering.
  - `racing-install-rf2-plugin` installs and enables the rF2 plugin.
- **Step 3, AMS2**: `Ams2Spec` over `$pcars2$`, gated on version 14 and game state.
  - Gaps are estimated from track position.
  - Penalties name their type: warnings, drive-through, stop-and-go, disqualification.
- **Step 4, app**:
  - Game rules and prompts for all three.
  - `get_fuel_status` reports virtual energy and the limiting resource (LMU), and estimates timed-race laps, including AMS2's extra laps after the clock.
  - Penalty and track-limit events; each counted cut gets an optional, gentle reminder.
  - The agent resets its conversation when a new session starts, for example after a restarted race.
- **Tests**: decoder and integration tests use synthetic data only. Recordings stay local.
- **Findings that differ from the headers or docs** (all handled in the decoders):
  - LMU numbers pit states 4 = stopped and 5 = exiting, where rF2 uses 3 and 4.
  - rF2 tyre temperatures are in Kelvin, and 0 while in the garage.
  - AMS2 reports tyre pressures in kPa, time remaining and session length in seconds, and brake bias as the rear share.
  - LMU exposes no penalty type. Only the pending count and track-limit steps are available (4 steps per point; one step for each cut where the advantage was kept).
- **Still open**:
  - EVO, once its telemetry settles.
  - Compression for recordings (rF2/LMU frames are about 0.3 MB).
  - LMU's REST API (port 6397) for penalty types, weather forecast and the pit menu: Phase 6, as an `HttpBuffer` in a `CompositeBuffer`.

### Phase 6: Extensions
- Additional realtime and turn-based providers, more event rules and strategy tools (pit window, undercut analysis, weather outlook), post-session summaries from stored data, the optional wake-up signal.

## 11. Repository layout

See `docs/architecture.md` for the roles of the main classes and the "Adding a game" checklist.

```
race-engineer/
  src/racing/
    common/        canonical.py (model + NativeCode + CANONICAL_FIELDS), serde.py, units.py, race_math.py,
                   events/catalog.py (EventType, EVENT_CATALOG), events/penalties.py (PenaltyCategory,
                   PenaltyKind), games.py (GameRules), config.py, db.py (migrations, upsert statements),
                   gemini_schema.py, schema.sql, migrations/
    sampler/
      main.py, sampler.py (tick loop), session_store.py, context.py, completed_lap.py,
      game_spec.py (GameSpec, TransportExtension), registry.py (GAME_SPECS)
      buffers/     base.py (SlotStore), udp.py, shm.py, shm_consistency.py, win32_mapping.py,
                   composite.py, replay.py, acc_broadcast.py
      protocols/   acc_broadcast.py, acc_broadcasting_settings.py
      decoders/    base.py, field_map.py, overrides.py (FrameOverride), standings.py,
                   components/ (game_clock.py, session_uid.py, penalties.py, lap_validity.py)
      games/       ac/ (structs, ac, app, acc, broadcast, acc_brake_bias.yaml), rf2/ (structs, rf2, lmu),
                   ams2/ (structs, ams2), f1/ (records, f1_25, f1_26, penalties, auto)
      sinks/       base.py, current_state.py, samples.py, traces.py, laps.py, events.py
      rules/       base.py, debounce.py, flags.py, fuel.py, laps.py, pit.py, position.py,
                   native.py, flashback.py, race_finish.py, neighbors.py
    cli/           harness.py (racing-harness: tools, events and the agent, optionally over a replay)
    app/
      harness/     harness.py, records.py, registry.py, event_feed.py,
                   repositories/, services/ (base.py TelemetryService, bundle.py HarnessServices, health.py, ...),
                   tools/, subscriptions/
      agent/       engineer.py, policy.py, prompt.py, scheduler.py, audio/, voice/
    devtools/      record.py, replay.py, golden.py, inspect_db.py, layout_check.py, install_*.py, simulate_db.py
  tests/           by component (common/, sampler/, app/, devtools/), golden/ snapshots, support/ helpers,
                   test_architecture.py; synthetic data only, recordings stay local (data/)
  docs/            architecture.md, setup/
  IMPLEMENTATION_PLAN.md
```

`tests/test_architecture.py` enforces the layering (the agent imports only the `Harness` interface, `common` is the only code shared by both processes).

## 12. Testing

- **Decoders**: replay recorded fixtures per game and assert on the canonical frame.
- **Consistency**: feed deliberately torn, out-of-range or reordered snapshots and assert they are rejected or retried.
- **Safe open**: a mapping smaller than the expected struct is rejected without crashing, a missing mapping is reported as "game not running", and a stalled counter triggers a re-open.
- **Composite sources**: with ACC-style shared memory and UDP slots on different clocks, each field comes from its declared primary source, and disabling the optional transport makes dependent fields unavailable.
- **Capabilities**: assert that each field map's declared coverage matches the fields actually populated.
- **Sinks**: scripted frame sequences, including a lap change, a session restart, and a single-sample glitch that must not fire an event.
- **Repositories, services and tools**: run against a DB built from a replay, including unavailable fields and stale data.
- **Event flow**: events with `valid_until` in the past are dropped, cursor starts at the latest ID, mandatory events cannot be unsubscribed, mute expires.
- **Policy**: a burst of events in a short window, and a driver interruption during a proactive response.
- **Voice pipeline with fakes**: deterministic fake STT, LLM and TTS, so full turns run offline.
- **Voice replay**: run a replayed race end to end with scripted driver clips, logging the text at every stage.
- **Cancellation**: pressing the button mid-speech stops playback and all tasks within a short bound, and no stale audio plays afterwards.
- **Priority, callout preemption and re-queue expiry**: a driver turn preempts queued proactive turns; fixed callouts routed through `TurnScheduler` preempt proactive LLM turns; `critical` callouts interrupt a driver answer while non-critical ones wait; while PTT is held, non-critical callouts are queued and critical ones play a short alert tone and also queue the full spoken callout to play after release unless `valid_until` has passed; a callout cancelled by a button press is re-queued only if its event's `valid_until` has not passed; stale events are dropped.
- **Voice configuration validation**: invalid combinations (audio-only LLM with no STT and no audio input support) fail at startup with a clear message.
- **Audio frame pass-through and transcript capture**: in Level 3 (`emits_audio=true`), `think` yields `TextDelta | AudioFrame`, `synthesize` passes `AudioFrame` through unchanged while synthesizing text, and the assistant transcript is still captured and saved into history.
- **No raw audio in old history**: in audio-input levels (STT skipped), `audio_in` is sent only on the current turn and older user turns in history store a transcript (from provider input transcription or parallel `history_stt`), never raw audio bytes.
- **Wheel device binding and keyboard fallback**: push-to-talk resolves the wheel by GUID or name substring when Windows device indices change, the bind helper captures and writes the config, and the keyboard fallback works when the wheel is unplugged.
- **Tail pad and pre-roll**: captured clips include `pre_roll_ms` before the press and `tail_pad_ms` after release, and the in-memory pre-roll ring buffer stays in memory, is discarded unless the button is pressed, and is never sent anywhere.
- **Tool loop**: tool results with `available=false` or old `data_age` lead to an honest answer, never invented numbers.
- **Compaction**: history stays within budget and a race summary survives.
- **STT vocabulary**: a small set of recorded clips with racing terms and driver names, with a measured error rate.
- **Process split**: kill and restart the app while the sampler keeps writing, and the sampler while the app runs (heartbeat goes stale, tools report it).
- **Manual**: run the whole system against a replayed race before testing live.

## 13. Risks and open questions

| Risk or question | Mitigation |
|---|---|
| Telemetry availability differs per game and may be missing key fields | Field maps, derived metrics, explicit unavailable results, capability-filtered tools and events |
| Torn reads from shared memory | Copy-then-parse, game counters where available, sanity checks, event debouncing |
| Crashes from opening shared memory (truncated pointers, struct larger than the mapping) | Safe-open helper with explicit `argtypes`/`restype`, `VirtualQuery` size check, read-only mapping, `faulthandler` in development |
| Games offering both shared memory and UDP deliver streams that are out of sync | One primary source per field, one authority per concept, per-domain freshness |
| Block names or layouts differ from documentation (EVO, LMU versions) | Candidate names in game profiles with fallbacks, interface-version checks, layouts extracted from the installed headers (`racing-layout-check`) |
| Header comments give the wrong units (AMS2 pressures, times and brake bias) | Probe every game live and confirm units against the in-game display before trusting the header |
| A game does not export what the agent would like to say (LMU penalty types, AMS2 rival gaps) | Prompts tell the agent what the game does not report so it never guesses; add other sources (LMU REST API) later |
| AC EVO telemetry may change while in early access | Defer EVO until the telemetry story settles |
| Some games need plugins or settings to expose shared memory | Document per-game setup and detect failure at startup with a clear message |
| Python polling jitter on Windows | Measure first, then a high-resolution timer or a small C/C++ helper |
| SQLite writer contention between processes | Table ownership, tiny app writes, `busy_timeout`, optionally a separate app-owned DB file |
| LLM latency makes live callouts too slow | Deterministic fixed-audio callouts for anything time-critical |
| Latency of the turn-based pipeline too high for conversation | Streaming, sentence-chunked TTS, fast models, fixed audio for time-critical events, measure per stage |
| Push-to-talk input not readable while the game is focused | V0 spike first, with keyboard and wheel alternatives, GUID/name matching and bind helper |
| STT errors on racing vocabulary and names | Vocabulary hints, have the model repeat back consequential actions such as subscription changes, or try the audio-in variant |
| Provider model and endpoint names or prices change (some TTS models are scheduled to retire) | Keep providers behind component interfaces and configuration, verify docs at build time |
| Overlapping speech from several sources | Single audio owner, `TurnScheduler` priorities (including critical callout rules), one cancellation token |
| Free-tier data used for provider training | Use paid tiers or local models for anything sensitive |
| Event floods on the opening lap | Throttling, dedup and tiering in `EventPolicy` |
| Stale events spoken late | `valid_until`, paired clear events |
| Realtime session limits or manual push-to-talk turn-boundary quirks (`resync_session()`, VAD off) | Verify provider turn-boundary control early in V2, implement `resync_session()`, and keep `TurnBasedBackend` (`STT`/`LLMClient`/`TTS`) behind `VoiceBackend` as an extension/fallback |
| Struct layouts change between game updates | Version checks in decoders and recorded fixtures to catch regressions |
| Game and API terms | Check each game's telemetry usage terms, and each provider's API limits and cost for long sessions |
| Process split needs to change later | Harness package boundary behind a narrow interface |

## 14. Definition of done for the prototype

- F1 and one shared-memory game both feed the same canonical schema through the same sampler, sinks and database.
- The driver can ask push-to-talk questions mid-race and get correct, tool-backed answers with data age stated when relevant.
- Yellow flags, safety car, low fuel and chequered flag are announced without prompting, respecting subscriptions.
- The agent can list, subscribe to, unsubscribe from and mute event types on request.
- Tools and events degrade cleanly when a game lacks data or telemetry stops.
- A recorded session replays end to end without launching a game.
