// The Voice settings: pick how the engineer talks (realtime or a turn-based pipeline), then only
// the settings that apply to it. Fields still go through SchemaForm, so validation, reset and
// change markers work the same as on the other tabs.

import { type ReactNode, useEffect, useId, useState } from "react";
import { api } from "../lib/api";
import { isSection, type LeafNode, type SchemaNode, type SectionNode, shownValue } from "../lib/configForm";
import { Field, Section, useForm } from "./SchemaForm";

const TEXT_ONLY_LLM_PROVIDERS = new Set(["ollama", "openrouter"]);

export interface VoiceCatalog {
  provider_names: Record<string, string>;
  voices: Record<string, string[]>;
  realtime_models: Record<string, string[]>;
  stt_models: Record<string, string[]>;
  llm_models: Record<string, { model: string; accepts_audio: boolean; emits_audio: boolean }[]>;
  tts_models: Record<string, string[]>;
  voice_docs: Record<string, string>;
  defaults: {
    stt: Record<string, string>; llm: Record<string, string>; tts: Record<string, string>; voice: Record<string, string>;
  };
}

function useCatalog(): VoiceCatalog | null {
  const [catalog, setCatalog] = useState<VoiceCatalog | null>(null);
  useEffect(() => {
    api.get<VoiceCatalog>("/api/config/catalog").then(setCatalog).catch(() => setCatalog(null));
  }, []);
  return catalog;
}

function nodeAt(root: SectionNode, path: string): SchemaNode | undefined {
  let node: SchemaNode | undefined = root;
  for (const key of path.split(".")) {
    if (!node || !isSection(node)) return undefined;
    node = node.fields[key];
  }
  return node;
}

/** The value a field shows (pending edit, default, or current). */
function useValue(root: SectionNode) {
  const { draft, effective } = useForm();
  return (path: string) => {
    const node = nodeAt(root, path.replace(/^voice\./, ""));
    return node ? shownValue(draft, effective, path, node) : undefined;
  };
}

/** A text input with suggestions; any value can still be typed. */
function Suggest({ value, options, placeholder, onChange, disabled }: {
  value: unknown; options: string[]; placeholder?: string; onChange: (v: string | null) => void; disabled?: boolean;
}) {
  const id = useId();
  return (
    <>
      <input type="text" list={id} disabled={disabled} value={value === null || value === undefined ? "" : String(value)}
             placeholder={placeholder} onChange={(e) => onChange(e.target.value || null)} />
      <datalist id={id}>{options.map((o) => <option key={o} value={o} />)}</datalist>
    </>
  );
}

/** A model dropdown; the empty option saves null (the provider's default model). A value that is
 *  not in the list (typed into config.yaml) stays selectable so it is not silently dropped. */
function ModelSelect({ value, options, defaultModel, onChange }: {
  value: unknown; options: string[]; defaultModel?: string; onChange: (v: string | null) => void;
}) {
  const current = value === null || value === undefined ? "" : String(value);
  const all = current && !options.includes(current) ? [current, ...options] : options;
  return (
    <select value={current} onChange={(e) => onChange(e.target.value || null)}>
      <option value="">{defaultModel ? `Default (${defaultModel})` : "Provider default"}</option>
      {all.map((m) => <option key={m} value={m}>{m}</option>)}
    </select>
  );
}

function defaultVoice(catalog: VoiceCatalog | null, provider: string | undefined): string {
  const voice = provider ? catalog?.defaults.voice?.[provider] : undefined;
  return voice ? `Default (${voice})` : "Provider default";
}

function StrategyPicker({ value }: { value: string }) {
  const { set } = useForm();
  const options = [
    { key: "realtime", title: "Realtime", text: "One speech-to-speech model: the quickest replies." },
    { key: "turn_based", title: "Turn-based", text: "Speech-to-text, a language model, then text-to-speech: mix providers and models." },
  ];
  return (
    <div className="strategy">
      {options.map((o) => (
        <button key={o.key} type="button" className={value === o.key ? "on" : ""} onClick={() => set("voice.strategy", o.key)}>
          <strong>{o.title}</strong>
          <span>{o.text}</span>
        </button>
      ))}
    </div>
  );
}

function RealtimeSettings({ root, catalog }: { root: SectionNode; catalog: VoiceCatalog | null }) {
  const { set } = useForm();
  const value = useValue(root);
  const model = String(value("voice.realtime.model") ?? "");
  const provider = Object.entries(catalog?.realtime_models ?? {}).find(([, ms]) => ms.includes(model))?.[0];
  const voices = provider ? catalog?.voices[provider] ?? [] : [];
  const realtime = nodeAt(root, "realtime") as SectionNode;
  return (
    <fieldset className="section">
      <legend>Realtime model</legend>
      <Field path="voice.realtime.model" node={realtime.fields.model as LeafNode}>
        <select value={model} onChange={(e) => set("voice.realtime.model", e.target.value)}>
          {Object.entries(catalog?.realtime_models ?? { "": [model] }).map(([p, models]) => (
            <optgroup key={p} label={catalog?.provider_names[p] ?? p}>
              {models.map((m) => <option key={m} value={m}>{m}</option>)}
            </optgroup>
          ))}
        </select>
      </Field>
      <Field path="voice.realtime.voice" node={realtime.fields.voice as LeafNode}
             labelHref={provider ? catalog?.voice_docs[provider] : undefined}>
        <Suggest value={value("voice.realtime.voice")} options={voices}
                 placeholder={defaultVoice(catalog, provider)}
                 onChange={(v) => set("voice.realtime.voice", v)} />
      </Field>
      <details className="advanced">
        <summary>Advanced</summary>
        <Field path="voice.realtime.session_max_age_s" node={realtime.fields.session_max_age_s as LeafNode} />
        <Field path="voice.realtime.endpoint" node={realtime.fields.endpoint as LeafNode} />
      </details>
    </fieldset>
  );
}

type Stage = "stt" | "llm" | "tts";

function ProviderSelect({ stage, root, catalog, optional }: {
  stage: Stage; root: SectionNode; catalog: VoiceCatalog | null; optional: boolean;
}) {
  const { set } = useForm();
  const value = useValue(root);
  const path = `voice.turn_based.${stage}`;
  const on = value(path) !== null;
  const providerNode = nodeAt(root, `turn_based.${stage}.provider`) as LeafNode;
  const provider = on ? String(value(`${path}.provider`) ?? "") : "";
  return (
    <select value={provider} onChange={(e) => {
      const next = e.target.value;
      // A new provider starts from its default model (null = the provider's default).
      set(path, next ? { provider: next, model: null } : null);
    }}>
      {optional ? <option value="">None</option> : null}
      {(providerNode.choices ?? []).map((p) => <option key={p} value={p}>{catalog?.provider_names[p] ?? p}</option>)}
    </select>
  );
}

function StageCard({ stage, title, root, catalog, optional, offText, children }: {
  stage: Stage; title: string; root: SectionNode; catalog: VoiceCatalog | null; optional: boolean; offText: string;
  children: (provider: string) => ReactNode;
}) {
  const value = useValue(root);
  const path = `voice.turn_based.${stage}`;
  const on = value(path) !== null;
  const provider = on ? String(value(`${path}.provider`) ?? "") : "";
  return (
    <div className={`stage${on ? "" : " off"}`}>
      <h3>{title}</h3>
      <ProviderSelect stage={stage} root={root} catalog={catalog} optional={optional} />
      <div className="stage-body">{on ? children(provider) : <p className="muted small">{offText}</p>}</div>
    </div>
  );
}

function PipelineSettings({ root, catalog }: { root: SectionNode; catalog: VoiceCatalog | null }) {
  const { set } = useForm();
  const value = useValue(root);
  const tb = nodeAt(root, "turn_based") as SectionNode;
  const leaf = (stage: Stage, key: string) => (tb.fields[stage] as SectionNode).fields[key] as LeafNode;
  const llmModel = String(value("voice.turn_based.llm.model") ?? "");
  const llmProvider = String(value("voice.turn_based.llm.provider") ?? "gemini");
  const caps = catalog?.llm_models[llmProvider]?.find((m) => m.model === llmModel);
  const hears = value("voice.turn_based.llm.accepts_audio") === true;
  const speaks = value("voice.turn_based.llm.emits_audio") === true;
  const textOnly = TEXT_ONLY_LLM_PROVIDERS.has(llmProvider);
  const modelField = (stage: Stage, provider: string, options: string[]) => (
    <Field path={`voice.turn_based.${stage}.model`} node={leaf(stage, "model")}>
      {options.length ? (
        <ModelSelect value={value(`voice.turn_based.${stage}.model`)} options={options}
                     defaultModel={catalog?.defaults[stage][provider]}
                     onChange={(v) => set(`voice.turn_based.${stage}.model`, v)} />
      ) : (
        // No list to pick from (Piper takes a path to a local .onnx voice).
        <Suggest value={value(`voice.turn_based.${stage}.model`)} options={[]}
                 placeholder={provider === "piper" ? "path\\to\\voice.onnx" : TEXT_ONLY_LLM_PROVIDERS.has(provider) && stage === "llm" ? "Model name (required)" : "Provider default"}
                 onChange={(v) => set(`voice.turn_based.${stage}.model`, v)} />
      )}
    </Field>
  );
  const voiceField = (stage: "llm" | "tts", provider: string) => (
    <Field path={`voice.turn_based.${stage}.voice`} node={leaf(stage, "voice")} labelHref={catalog?.voice_docs[provider]}>
      <Suggest value={value(`voice.turn_based.${stage}.voice`)} options={catalog?.voices[provider] ?? []}
               placeholder={defaultVoice(catalog, provider)} onChange={(v) => set(`voice.turn_based.${stage}.voice`, v)} />
    </Field>
  );

  return (
    <>
      <div className="pipeline">
        <StageCard stage="stt" title="1 · Speech to text" root={root} catalog={catalog} optional
                   offText={hears ? "The language model hears you directly." : "Needed unless the language model hears audio."}>
          {(provider) => (
            <>
              {modelField("stt", provider, catalog?.stt_models[provider] ?? [])}
              <Field path="voice.turn_based.stt.language" node={leaf("stt", "language")} />
              <details className="advanced"><summary>Advanced</summary>
                <Field path="voice.turn_based.stt.endpoint" node={leaf("stt", "endpoint")} />
              </details>
            </>
          )}
        </StageCard>
        <span className="pipe-arrow">→</span>
        <StageCard stage="llm" title="2 · Language model" root={root} catalog={catalog} optional={false} offText="">
          {(provider) => (
            <>
              {modelField("llm", provider, (catalog?.llm_models[provider] ?? []).map((m) => m.model))}
              <Field path="voice.turn_based.llm.accepts_audio" node={leaf("llm", "accepts_audio")}>
                <label><input type="checkbox" checked={hears}
                              disabled={textOnly ? !hears : caps ? !caps.accepts_audio && !hears : false}
                              title={textOnly ? "Not supported by this provider (text only)" : undefined}
                              onChange={(e) => set("voice.turn_based.llm.accepts_audio", e.target.checked)} /> Hears your voice directly</label>
              </Field>
              <Field path="voice.turn_based.llm.emits_audio" node={leaf("llm", "emits_audio")}>
                <label><input type="checkbox" checked={speaks}
                              disabled={textOnly ? !speaks : caps ? !caps.emits_audio && !speaks : false}
                              title={textOnly ? "Not supported by this provider (text only)" : undefined}
                              onChange={(e) => set("voice.turn_based.llm.emits_audio", e.target.checked)} /> Speaks itself</label>
              </Field>
              {speaks ? voiceField("llm", provider) : null}
              <details className="advanced"><summary>Advanced</summary>
                <Field path="voice.turn_based.llm.temperature" node={leaf("llm", "temperature")} />
                <Field path="voice.turn_based.llm.max_output_tokens" node={leaf("llm", "max_output_tokens")} />
                <Field path="voice.turn_based.llm.endpoint" node={leaf("llm", "endpoint")} />
              </details>
            </>
          )}
        </StageCard>
        <span className="pipe-arrow">→</span>
        <StageCard stage="tts" title="3 · Text to speech" root={root} catalog={catalog} optional
                   offText={speaks ? "The language model speaks itself." : "Needed unless the language model speaks itself."}>
          {(provider) => (
            <>
              {modelField("tts", provider, catalog?.tts_models[provider] ?? [])}
              {provider === "piper" ? null : voiceField("tts", provider)}
              <details className="advanced"><summary>Advanced</summary>
                <Field path="voice.turn_based.tts.endpoint" node={leaf("tts", "endpoint")} />
              </details>
            </>
          )}
        </StageCard>
      </div>
      <details className="advanced">
        <summary>Advanced</summary>
        <Section path="voice.turn_based.history_stt" node={tb.fields.history_stt as SectionNode} />
        {["max_history_turns", "max_history_chars", "keep_recent_turns", "pending_context_max_items",
          "pending_context_ttl_s", "max_tool_rounds"].map((key) => (
          <Field key={key} path={`voice.turn_based.${key}`} node={tb.fields[key] as LeafNode} />
        ))}
      </details>
    </>
  );
}

export function VoiceTab({ root }: { root: SectionNode }) {
  const value = useValue(root);
  const catalog = useCatalog();
  const strategy = String(value("voice.strategy") ?? "realtime");
  return (
    <>
      <StrategyPicker value={strategy} />
      {strategy === "turn_based"
        ? <PipelineSettings root={root} catalog={catalog} />
        : <RealtimeSettings root={root} catalog={catalog} />}
      <Section path="voice.providers" node={nodeAt(root, "providers") as SectionNode} />
      <Section path="voice.push_to_talk" node={nodeAt(root, "push_to_talk") as SectionNode} />
      <Section path="voice.audio" node={nodeAt(root, "audio") as SectionNode} />
    </>
  );
}
