// How the config editor presents each key: a friendly label, a short help line, and whether
// it is tucked under "Advanced" or drawn by a custom control instead. Keys not listed here
// fall back to their name and the first sentence of the example file's comment.

export interface UiHint {
  label?: string;
  /** Short help; null hides it. */
  help?: string | null;
  advanced?: boolean;
  /** Drawn by a custom control (e.g. the push-to-talk bindings), not as a field. */
  hidden?: boolean;
  choiceLabels?: Record<string, string>;
}

export const HINTS: Record<string, UiHint> = {
  // Game
  "sampler.game_id": { label: "Game", help: null },
  "sampler.tick_hz": { label: "Samples per second", help: null, advanced: true },
  "sampler.shm": { label: "Shared memory", advanced: true },
  "sampler.shm.stall_s": { label: "Reconnect after (s)", help: "Reopen the game's data when it stops updating this long." },
  "sampler.games.ac": { label: "Assetto Corsa" },
  "sampler.games.ac.app": { label: "In-game app" },
  "sampler.games.ac.app.enabled": { label: "Use the AiRaceEngineer app", help: "Adds other cars and lap validity. Install it with racing.devtools.install_ac_app." },
  "sampler.games.acc": { label: "Assetto Corsa Competizione" },
  "sampler.games.acc.broadcast": { label: "Broadcasting API" },
  "sampler.games.acc.broadcast.enabled": { label: "Use the broadcasting API", help: "Adds other cars, gaps and lap validity." },
  "sampler.games.acc.broadcast.host": { label: "Host", help: null, advanced: true },
  "sampler.games.acc.broadcast.port": { label: "Port", help: "auto reads it from ACC's broadcasting.json.", advanced: true },
  "sampler.games.acc.broadcast.password": { label: "Password", help: null, advanced: true },
  "sampler.games.acc.broadcast.command_password": { label: "Command password", help: null, advanced: true },
  "sampler.games.acc.broadcast.update_ms": { label: "Update interval (ms)", help: null, advanced: true },
  "sampler.games.f1": { label: "F1" },
  "sampler.games.f1.udp": { label: "UDP telemetry" },
  "sampler.games.f1.udp.host": { label: "Listen address", help: null, advanced: true },
  "sampler.games.f1.udp.port": { label: "Port", help: "Must match the UDP port in the game's telemetry settings." },
  "sampler.games.lmu": { label: "Le Mans Ultimate" },
  "sampler.games.lmu.source": {
    label: "Data source", help: null,
    choiceLabels: { builtin: "LMU's own export (Enable Plugins)", rf2_plugin: "rFactor 2 shared-memory plugin" },
  },

  // Voice
  "voice.strategy": { hidden: true },
  "voice.providers": { label: "API keys" },
  "voice.providers.gemini": { label: "Google Gemini" },
  "voice.providers.gemini.api_key": { label: "API key", help: null },
  "voice.providers.gemini.base_url": { label: "Base URL", help: null, advanced: true },
  "voice.providers.openai": { label: "OpenAI" },
  "voice.providers.openai.api_key": { label: "API key", help: null },
  "voice.providers.openai.base_url": { label: "Base URL", help: null, advanced: true },
  "voice.push_to_talk": { label: "Push to talk" },
  "voice.push_to_talk.source": {
    label: "Talk with", help: null,
    choiceLabels: { both: "Keyboard or wheel", keyboard: "Keyboard", wheel: "Wheel", none: "Always on (no button)" },
  },
  "voice.push_to_talk.key_binding": { hidden: true },
  "voice.push_to_talk.wheel_device": { hidden: true },
  "voice.push_to_talk.wheel_button": { hidden: true },
  "voice.push_to_talk.min_clip_ms": { label: "Ignore taps shorter than (ms)", help: null, advanced: true },
  "voice.push_to_talk.max_clip_ms": { label: "Longest message (ms)", help: null, advanced: true },
  "voice.push_to_talk.pre_roll_ms": { label: "Keep before press (ms)", help: null, advanced: true },
  "voice.push_to_talk.tail_pad_ms": { label: "Keep after release (ms)", help: null, advanced: true },
  "voice.push_to_talk.silence_gate_enabled": { label: "Drop silent messages", help: null, advanced: true },
  "voice.push_to_talk.min_rms_dbfs": { label: "Minimum level (dBFS)", help: null, advanced: true },
  "voice.push_to_talk.min_snr_db": { label: "Above background noise by (dB)", help: null, advanced: true },
  "voice.push_to_talk.max_gate_dbfs": { label: "Noise threshold cap (dBFS)", help: null, advanced: true },
  "voice.push_to_talk.min_speech_ms": { label: "Minimum speech (ms)", help: null, advanced: true },
  "voice.realtime.model": { label: "Model", help: null },
  "voice.realtime.voice": { label: "Voice", help: null },
  "voice.realtime.session_max_age_s": { label: "Reconnect every (s)", help: "Renews the session before the provider's time limit.", advanced: true },
  "voice.realtime.endpoint": { label: "Endpoint URL", help: null, advanced: true },
  "voice.turn_based.stt.model": { label: "Model", help: "Faster Whisper: medium and larger use the GPU when available." },
  "voice.turn_based.stt.language": { label: "Language", help: "e.g. en; empty detects it." },
  "voice.turn_based.stt.endpoint": { label: "Endpoint URL", help: null },
  "voice.turn_based.llm.model": { label: "Model", help: null },
  "voice.turn_based.llm.accepts_audio": { label: "Audio in", help: null },
  "voice.turn_based.llm.emits_audio": { label: "Audio out", help: null },
  "voice.turn_based.llm.voice": { label: "Voice", help: null },
  "voice.turn_based.llm.temperature": { label: "Temperature", help: null },
  "voice.turn_based.llm.max_output_tokens": { label: "Max reply tokens", help: null },
  "voice.turn_based.llm.endpoint": { label: "Endpoint URL", help: null },
  "voice.turn_based.tts.model": { label: "Model", help: null },
  "voice.turn_based.tts.voice": { label: "Voice", help: null },
  "voice.turn_based.tts.endpoint": { label: "Endpoint URL", help: null },
  "voice.turn_based.history_stt": { label: "Transcribe for the radio log", help: "Only needed when the LLM hears audio directly.", advanced: true },
  "voice.turn_based.max_history_turns": { label: "History turns", help: null, advanced: true },
  "voice.turn_based.max_history_chars": { label: "History characters", help: null, advanced: true },
  "voice.turn_based.keep_recent_turns": { label: "Turns kept when trimming", help: null, advanced: true },
  "voice.turn_based.pending_context_max_items": { label: "Queued updates", help: null, advanced: true },
  "voice.turn_based.pending_context_ttl_s": { label: "Queued updates expire after (s)", help: null, advanced: true },
  "voice.turn_based.max_tool_rounds": { label: "Tool rounds per answer", help: null, advanced: true },
  "voice.audio": { label: "Audio devices" },
  "voice.audio.input_device": { label: "Microphone", help: null },
  "voice.audio.output_device": { label: "Speakers / headset", help: null },
  "voice.audio.sample_rate_hz": { label: "Sample rate (Hz)", help: null, advanced: true },
  "voice.audio.channels": { label: "Channels", help: null, advanced: true },
  "voice.audio.duck_game_audio": { label: "Lower game audio while the engineer speaks", help: null, advanced: true },
  "voice.audio.callouts_dir": { label: "Callout sounds folder", help: null, advanced: true },

  // Database
  "db.path": { label: "Race history database", help: null },
  "db.busy_timeout_ms": { label: "Lock timeout (ms)", help: null, advanced: true },

  // GUI
  "gui.host": { label: "Listen address", help: "0.0.0.0 lets other devices on your network connect." },
  "gui.port": { label: "Port", help: null },
  "gui.allow_remote": { label: "Allow other devices", help: "There is no login: only on a network you trust." },
  "gui.open_browser": { label: "Open the browser on start", help: null },
  "gui.autostart": { label: "Start the sampler and engineer", help: "With racing-gui, on the live game." },
  "gui.recordings_dir": { label: "Recordings folder", help: "Where replays are picked from." },
  "gui.replay_db_path": { label: "Replay database", help: null, advanced: true },

  // General
  "log_level": { label: "Log level", help: null },
};

export function hintFor(path: string): UiHint {
  return HINTS[path] ?? {};
}

/** The first sentence of a long help text (the example file's comments run long). */
export function shortHelp(text: string | undefined): string | undefined {
  if (!text) return undefined;
  const cut = text.split(/(?<=\.)\s|\s\(/)[0];
  return cut.length > 140 ? `${cut.slice(0, 137)}…` : cut;
}
