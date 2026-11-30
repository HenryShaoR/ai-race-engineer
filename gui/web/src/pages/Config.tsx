// Edit config.yaml. Changes are validated by the server as you type and saved in one go;
// processes read the config when they start, so a save offers to restart the affected ones.

import { useCallback, useEffect, useMemo, useState } from "react";
import { FormProvider, SectionBody } from "../components/SchemaForm";
import { DeviceSelect, PttBindings } from "../components/VoiceSetup";
import { VoiceTab } from "../components/VoiceTab";
import { Badge, Card, PageHeader } from "../components/ui";
import { api, ApiError } from "../lib/api";
import { useGames } from "../lib/games";
import {
  type ConfigSchema, type Draft, emptyDraft, isDirty, isSection, movedKeysFix, type SectionNode, setValue,
  toRequest, unsetValue,
} from "../lib/configForm";

interface ConfigState {
  path: string;
  exists: boolean;
  comments_supported: boolean;
  load_error: string | null;
  values: Record<string, unknown>;
  effective: Record<string, unknown>;
}

interface SaveResult {
  comments_kept: boolean;
  restart_required: string[];
}

interface ValidationError {
  path: string | null;
  message: string;
}

const TABS = [
  { key: "sampler", title: "Game" },
  { key: "voice", title: "Voice" },
  { key: "db", title: "Database" },
  { key: "gui", title: "GUI" },
  { key: "general", title: "General" },
] as const;
type TabKey = (typeof TABS)[number]["key"];
const TAB_KEY = "config-tab";

function initialTab(): TabKey {
  try {
    const saved = localStorage.getItem(TAB_KEY);
    return TABS.some((t) => t.key === saved) ? (saved as TabKey) : "sampler";
  } catch {
    return "sampler";
  }
}

function errorsOf(err: unknown): ValidationError[] {
  return [{ path: null, message: err instanceof ApiError || err instanceof Error ? err.message : String(err) }];
}

async function validate(draft: Draft): Promise<ValidationError[]> {
  const resp = await fetch("/api/config/validate", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(toRequest(draft)),
  });
  if (resp.ok) return [];
  const body = await resp.json().catch(() => ({}));
  return body.errors ?? [{ path: null, message: body.error ?? resp.statusText }];
}

function RestartPrompt({ result, onDone }: { result: SaveResult; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const procs = result.restart_required.filter((name) => name !== "gui");
  const restart = async () => {
    setBusy(true);
    try {
      for (const name of procs) await api.post(`/api/processes/${name}/restart`);
      onDone();
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="notice">
      <strong>Saved.</strong>
      {result.comments_kept ? null : <span className="warn-text">Comments in config.yaml were not kept (install the gui extra: ruamel.yaml).</span>}
      {procs.length ? (
        <>
          <span>The running {procs.join(" and ")} still use{procs.length === 1 ? "s" : ""} the old settings.</span>
          <button className="primary" disabled={busy} onClick={restart}>Restart {procs.join(" and ")}</button>
        </>
      ) : null}
      {result.restart_required.includes("gui") ? <span className="muted">Restart racing-gui for the GUI settings to apply.</span> : null}
      <button className="link" onClick={onDone}>Dismiss</button>
    </div>
  );
}

export function Config() {
  const [schema, setSchema] = useState<ConfigSchema | null>(null);
  const [config, setConfig] = useState<ConfigState | null>(null);
  const [draft, setDraft] = useState<Draft>(emptyDraft);
  const [errors, setErrors] = useState<ValidationError[]>([]);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState<SaveResult | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [tab, setTabState] = useState<TabKey>(initialTab);
  const games = useGames();
  const setTab = (next: TabKey) => {
    setTabState(next);
    try { localStorage.setItem(TAB_KEY, next); } catch { /* remembering the tab is optional */ }
  };

  const reload = useCallback(async () => {
    try {
      const [s, c] = await Promise.all([api.get<ConfigSchema>("/api/config/schema"), api.get<ConfigState>("/api/config")]);
      setSchema(s);
      setConfig(c);
      setDraft(emptyDraft);
      setErrors([]);
      setLoadError(null);
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => { reload(); }, [reload]);

  // Something else wrote config.yaml (binding push-to-talk): re-read it, keep unsaved edits.
  const refreshFile = useCallback(() => {
    api.get<ConfigState>("/api/config").then(setConfig).catch((err) => setErrors(errorsOf(err)));
  }, []);
  const extras = useMemo(() => ({ "voice.push_to_talk": <PttBindings onBound={refreshFile} /> }), [refreshFile]);
  const widgets = useMemo(() => ({
    "voice.audio.input_device": (value: unknown, change: (v: unknown) => void) =>
      <DeviceSelect kind="audio_inputs" value={value} onChange={change} />,
    "voice.audio.output_device": (value: unknown, change: (v: unknown) => void) =>
      <DeviceSelect kind="audio_outputs" value={value} onChange={change} />,
  }), []);

  // Validate pending changes shortly after the last edit.
  useEffect(() => {
    if (!isDirty(draft)) {
      setErrors([]);
      return;
    }
    const timer = setTimeout(() => { validate(draft).then(setErrors).catch((err) => setErrors(errorsOf(err))); }, 350);
    return () => clearTimeout(timer);
  }, [draft]);

  const fieldErrors = useMemo(
    () => Object.fromEntries(errors.filter((e) => e.path).map((e) => [e.path as string, e.message])),
    [errors],
  );
  const set = useCallback((path: string, value: unknown) => setDraft((d) => setValue(d, path, value)), []);
  const unset = useCallback((path: string) => setDraft((d) => unsetValue(d, path)), []);

  const save = async (toSave: Draft) => {
    setSaving(true);
    try {
      const result = await api.put<SaveResult>("/api/config", toRequest(toSave));
      await reload();
      setSaved(result);
    } catch (err) {
      setErrors(errorsOf(err));
    } finally {
      setSaving(false);
    }
  };

  if (loadError) return <div className="page"><Card title="Configuration"><p className="bad-text">{loadError}</p></Card></div>;
  if (!schema || !config) return <div className="page"><p className="muted">Loading…</p></div>;

  const fix = config.load_error ? movedKeysFix(config.values) : null;
  const changes = Object.keys(draft.edits).length + draft.unsets.length;
  const general: SectionNode = {
    type: "object", doc: "", fields: Object.fromEntries(Object.entries(schema.fields).filter(([, node]) => !isSection(node))),
  };
  const gameLabels = Object.fromEntries(games.map((g) => [g.id, g.name]));

  return (
    <FormProvider value={{ draft, effective: config.effective, values: config.values, errors: fieldErrors,
                           gamesIndex: schema.games_index, set, unset,
                           choiceLabels: { "sampler.game_id": gameLabels }, extras, widgets }}>
      <div className="page config-page">
        <PageHeader title="Configuration"
                    subtitle={<><code>{config.path}</code>{config.exists ? null : " (not created yet: defaults in use)"}</>} />
        <div className="savebar">
          {config.comments_supported ? null : <Badge tone="warn">saving drops comments</Badge>}
          <span className="savebar-right">
            {changes ? <span>{changes} unsaved change{changes === 1 ? "" : "s"}</span> : <span className="muted">No changes</span>}
            {errors.length ? <Badge tone="bad">{errors.length} problem{errors.length === 1 ? "" : "s"}</Badge> : null}
            <button disabled={!changes || saving} onClick={() => setDraft(emptyDraft)}>Discard</button>
            <button className="primary" disabled={!changes || saving || errors.length > 0} onClick={() => save(draft)}>Save</button>
          </span>
        </div>
        {saved ? <RestartPrompt result={saved} onDone={() => setSaved(null)} /> : null}
        {config.load_error ? (
          <div className="notice bad">
            <strong>config.yaml does not load:</strong> <span>{config.load_error}</span>
            <span className="muted">The sampler and engineer will refuse to start until it is fixed.</span>
            {fix ? <button className="primary" disabled={saving} onClick={() => save(fix)}>Move to sampler.games.f1.udp</button> : null}
          </div>
        ) : null}
        {errors.length ? (
          <div className="notice bad">{errors.map((e, i) => <span key={i}>{e.message}</span>)}</div>
        ) : null}
        <nav className="tabs">
          {TABS.map((t) => {
            const inTab = (p: string) => (t.key === "general" ? !p.includes(".") : p.startsWith(`${t.key}.`));
            const dirty = Object.keys(draft.edits).some(inTab) || draft.unsets.some(inTab);
            const bad = errors.some((e) => e.path && inTab(e.path));
            return (
              <button key={t.key} className={tab === t.key ? "on" : ""} onClick={() => setTab(t.key)}>
                {t.title}{dirty ? " •" : ""}{bad ? <span className="dot bad" /> : null}
              </button>
            );
          })}
        </nav>
        <section className="tab-body">
          {tab === "general"
            ? <SectionBody path="" node={general} />
            : tab === "voice" && schema.fields.voice && isSection(schema.fields.voice)
              ? <VoiceTab root={schema.fields.voice} />
            : schema.fields[tab] && isSection(schema.fields[tab])
              ? <SectionBody path={tab} node={schema.fields[tab] as SectionNode} />
              : null}
        </section>
      </div>
    </FormProvider>
  );
}
