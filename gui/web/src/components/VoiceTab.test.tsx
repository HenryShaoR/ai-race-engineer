import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { emptyDraft, type SectionNode } from "../lib/configForm";
import { FormProvider, type FormContextValue } from "./SchemaForm";
import { VoiceTab } from "./VoiceTab";

const str = (extra = {}) => ({ type: "str" as const, nullable: true, ...extra });
const section = (fields: SectionNode["fields"], extra = {}): SectionNode => ({ type: "object", doc: "", fields, ...extra });
const stage = (providers: string[], nullable = true) => section({
  provider: { type: "str", nullable: false, choices: providers }, model: str(), language: str(), endpoint: str(),
  voice: str(), accepts_audio: { type: "bool", nullable: false }, emits_audio: { type: "bool", nullable: false },
  temperature: { type: "float", nullable: true }, max_output_tokens: { type: "int", nullable: true },
}, { nullable, default_null: false });

const VOICE = section({
  strategy: { type: "str", nullable: false, choices: ["realtime", "turn_based"] },
  providers: section({ gemini: section({ api_key: str({ secret: true }) }) }),
  push_to_talk: section({ source: { type: "str", nullable: true, choices: ["both", "keyboard", "none", "wheel"] } }),
  realtime: section({ model: str({ choices: ["gemini-3.8-live", "gpt-realtime-2.1"] }), voice: str(),
                      session_max_age_s: { type: "float", nullable: false }, endpoint: str() }),
  turn_based: section({
    stt: stage(["gemini", "faster_whisper", "openai"]), history_stt: stage(["gemini"]),
    llm: stage(["gemini", "openai", "ollama", "openrouter"], false), tts: stage(["gemini", "piper"]),
    max_history_turns: { type: "int", nullable: false }, max_history_chars: { type: "int", nullable: false },
    keep_recent_turns: { type: "int", nullable: false }, pending_context_max_items: { type: "int", nullable: false },
    pending_context_ttl_s: { type: "float", nullable: false }, max_tool_rounds: { type: "int", nullable: false },
  }),
  audio: section({ input_device: str() }),
});

const CATALOG = {
  provider_names: { gemini: "Google Gemini", openai: "OpenAI", ollama: "Ollama (local)", openrouter: "OpenRouter", faster_whisper: "Faster Whisper", piper: "Piper" },
  voices: { gemini: ["Orus", "Kore"], openai: ["cedar"] },
  voice_docs: { gemini: "https://example.test/gemini-voices", openai: "https://example.test/openai-voices" },
  realtime_models: { gemini: ["gemini-3.8-live"], openai: ["gpt-realtime-2.1"] },
  stt_models: { gemini: ["gemini-3.5-transcribe"], faster_whisper: ["tiny"], openai: [] },
  llm_models: { gemini: [{ model: "gemini-3.8-flash", accepts_audio: true, emits_audio: false }], openai: [], ollama: [], openrouter: [] },
  tts_models: { gemini: ["gemini-3.8-flash-lite-tts"], piper: [] },
  defaults: { stt: { gemini: "gemini-3.5-transcribe" }, llm: { gemini: "gemini-3.8-flash" }, tts: { gemini: "gemini-3.8-flash-lite-tts" },
              voice: { gemini: "Orus" } },
};

beforeEach(() => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(CATALOG), { status: 200 })));
});

function renderTab(voice: Record<string, unknown>) {
  const set = vi.fn();
  const ctx: FormContextValue = {
    draft: emptyDraft, effective: { voice }, values: {}, errors: {}, gamesIndex: {}, set, unset: vi.fn(),
  };
  render(<FormProvider value={ctx}><VoiceTab root={VOICE} /></FormProvider>);
  return set;
}

const turnBased = {
  strategy: "turn_based",
  turn_based: {
    stt: { provider: "gemini", model: "gemini-3.5-transcribe" }, history_stt: null,
    llm: { provider: "gemini", model: "gemini-3.8-flash", accepts_audio: false, emits_audio: false },
    tts: { provider: "gemini", model: "gemini-3.8-flash-lite-tts" },
  },
  realtime: { model: "gemini-3.8-live", voice: "Orus" },
};

describe("VoiceTab", () => {
  it("realtime shows only the realtime model and voice", async () => {
    const set = renderTab({ ...turnBased, strategy: "realtime" });
    await waitFor(() => expect(screen.getByRole("group", { name: "Google Gemini" })).toBeTruthy());
    expect(screen.queryByText("1 · Speech to text")).toBeNull();
    expect(screen.getByRole("link", { name: /Voice/ }).getAttribute("href")).toBe("https://example.test/gemini-voices");
    fireEvent.click(screen.getByText("Turn-based"));
    expect(set).toHaveBeenCalledWith("voice.strategy", "turn_based");
  });

  it("turn-based shows the three stages and switches one off with None", async () => {
    const set = renderTab(turnBased);
    expect(screen.getByText("1 · Speech to text")).toBeTruthy();
    expect(screen.getByText("3 · Text to speech")).toBeTruthy();
    expect(screen.queryByText("Realtime model")).toBeNull();
    const [sttProvider] = await screen.findAllByDisplayValue("Google Gemini"); // names come with the catalog
    fireEvent.change(sttProvider, { target: { value: "" } });
    expect(set).toHaveBeenCalledWith("voice.turn_based.stt", null);
    fireEvent.change(sttProvider, { target: { value: "faster_whisper" } });
    expect(set).toHaveBeenCalledWith("voice.turn_based.stt", { provider: "faster_whisper", model: null });
  });

  it("turn-based models are picked from a dropdown; the default option saves null", async () => {
    const set = renderTab({ ...turnBased, turn_based: { ...turnBased.turn_based, stt: { provider: "gemini", model: null } } });
    const select = await screen.findByDisplayValue("Default (gemini-3.5-transcribe)");
    expect(select.tagName).toBe("SELECT");
    fireEvent.change(select, { target: { value: "gemini-3.5-transcribe" } });
    expect(set).toHaveBeenCalledWith("voice.turn_based.stt.model", "gemini-3.5-transcribe");
    fireEvent.change(screen.getByDisplayValue("gemini-3.8-flash"), { target: { value: "" } });
    expect(set).toHaveBeenCalledWith("voice.turn_based.llm.model", null);
  });

  it("a stage that is off says why it may be off", () => {
    renderTab({ ...turnBased, turn_based: { ...turnBased.turn_based, stt: null,
      llm: { ...turnBased.turn_based.llm, accepts_audio: true } } });
    expect(screen.getByText("The language model hears you directly.")).toBeTruthy();
  });

  it("text-only LLM providers disable the audio checkboxes", async () => {
    renderTab({ ...turnBased, turn_based: { ...turnBased.turn_based,
      llm: { provider: "ollama", model: "qwen3:8b", accepts_audio: false, emits_audio: false } } });
    await screen.findByPlaceholderText("Model name (required)");
    const hears = screen.getByLabelText("Hears your voice directly") as HTMLInputElement;
    const speaks = screen.getByLabelText("Speaks itself") as HTMLInputElement;
    expect(hears.disabled).toBe(true);
    expect(speaks.disabled).toBe(true);

    renderTab(turnBased);
    await waitFor(() => {
      const geminiHears = screen.getAllByLabelText("Hears your voice directly")[1] as HTMLInputElement;
      expect(geminiHears.disabled).toBe(false);
    });
  });
});
