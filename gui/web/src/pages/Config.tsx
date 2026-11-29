// Edit config.yaml. Changes are validated by the server as you type and saved in one go;
// processes read the config when they start, so a save offers to restart the affected ones.

import { useCallback, useEffect, useMemo, useState } from "react";
import { FormProvider, SectionBody, fieldLabel } from "../components/SchemaForm";
import { Badge, Card } from "../components/ui";
import { api, ApiError } from "../lib/api";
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

const SECTION_ORDER = ["sampler", "voice", "db", "gui"];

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
  const top = Object.entries(schema.fields);
  const generalFields = top.filter(([, node]) => !isSection(node));
  const rank = (name: string) => (SECTION_ORDER.includes(name) ? SECTION_ORDER.indexOf(name) : SECTION_ORDER.length);
  const sections = top.filter(([, node]) => isSection(node)).sort(([a], [b]) => rank(a) - rank(b));
  const general: SectionNode = { type: "object", doc: "", fields: Object.fromEntries(generalFields) };

  return (
    <FormProvider value={{ draft, effective: config.effective, values: config.values, errors: fieldErrors,
                           gamesIndex: schema.games_index, set, unset }}>
      <div className="page config-page">
        <div className="savebar">
          <span className="muted"><code>{config.path}</code>{config.exists ? null : " (not created yet: defaults in use)"}</span>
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
        <div className="grid two">
          {sections.map(([name, node]) => (
            <Card key={name} title={fieldLabel(name)}>
              {(node as SectionNode).doc ? <p className="help">{(node as SectionNode).doc}</p> : null}
              <SectionBody path={name} node={node as SectionNode} />
            </Card>
          ))}
          <Card title="General"><SectionBody path="" node={general} /></Card>
        </div>
      </div>
    </FormProvider>
  );
}
