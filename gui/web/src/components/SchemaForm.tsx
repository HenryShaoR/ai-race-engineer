// Renders config sections and fields from the schema; the widget follows each field's node and
// the presentation (label, help, Advanced) follows lib/configUi.ts.

import { createContext, type ReactNode, useContext, useEffect, useState } from "react";
import {
  type Draft, isSection, isSecretMarker, type LeafNode, orderGameSections, parseInput, type SchemaNode,
  type SectionNode, setInFile, shownValue,
} from "../lib/configForm";
import { hintFor, shortHelp } from "../lib/configUi";

export interface FormContextValue {
  draft: Draft;
  effective: unknown;
  values: unknown;
  errors: Record<string, string>;
  gamesIndex: Record<string, string | null>;
  set: (path: string, value: unknown) => void;
  unset: (path: string) => void;
  /** Option labels known only at runtime (e.g. game names), by field path. */
  choiceLabels?: Record<string, Record<string, string>>;
  /** Custom controls drawn at the top of a section, by section path. */
  extras?: Record<string, ReactNode>;
  /** Custom inputs replacing a field's default widget, by field path. */
  widgets?: Record<string, (value: unknown, set: (value: unknown) => void) => ReactNode>;
}

const FormContext = createContext<FormContextValue | null>(null);
export const FormProvider = FormContext.Provider;

export function useForm(): FormContextValue {
  const ctx = useContext(FormContext);
  if (!ctx) throw new Error("SchemaForm used outside FormProvider");
  return ctx;
}

export function fieldLabel(name: string): string {
  return name.replace(/_/g, " ").replace(/\b(db|udp|stt|tts|llm|ac|acc|lmu|f1|gui|abs|tc|snr)\b/gi, (m) => m.toUpperCase())
    .replace(/^\w/, (c) => c.toUpperCase());
}

export function labelFor(path: string): string {
  return hintFor(path).label ?? fieldLabel(path.split(".").pop() ?? path);
}

function helpFor(path: string, node: SchemaNode): string | undefined {
  const hint = hintFor(path);
  if (hint.help === null) return undefined;
  return hint.help ?? shortHelp(node.help);
}

function NumberInput({ node, value, onValue }: { node: LeafNode; value: unknown; onValue: (v: unknown) => void }) {
  const [text, setText] = useState(value === null || value === undefined ? "" : String(value));
  const [bad, setBad] = useState(false);
  useEffect(() => {
    setText(value === null || value === undefined ? "" : String(value));
    setBad(false);
  }, [value]);
  return (
    <input
      type="text" inputMode="decimal" className={bad ? "invalid" : ""} value={text}
      placeholder={node.nullable ? "none" : ""}
      onChange={(e) => {
        setText(e.target.value);
        const parsed = parseInput(node, e.target.value);
        setBad(parsed === undefined);
        if (parsed !== undefined) onValue(parsed);
      }}
    />
  );
}

function SecretInput({ path, value }: { path: string; value: unknown }) {
  const { set, unset, draft } = useForm();
  const edited = path in draft.edits ? draft.edits[path] : undefined;
  const stored = isSecretMarker(value) && value.set;
  return (
    <span className="field-row">
      <input
        type="password" autoComplete="new-password" value={typeof edited === "string" ? edited : ""}
        placeholder={stored ? "Saved (type to replace)" : "Not set"}
        onChange={(e) => (e.target.value ? set(path, e.target.value) : unset(path))}
      />
      {stored ? <button type="button" className="link" onClick={() => unset(path)}>Clear</button> : null}
    </span>
  );
}

export function ChoiceSelect({ path, node, value, onChange, disabled }: {
  path: string; node: LeafNode; value: unknown; onChange: (v: string | null) => void; disabled?: boolean;
}) {
  const { choiceLabels } = useForm();
  const labels = hintFor(path).choiceLabels ?? choiceLabels?.[path] ?? {};
  const current = value === null || value === undefined ? "" : String(value);
  const choices = node.choices ?? [];
  const options = choices.includes(current) || current === "" ? choices : [current, ...choices];
  return (
    <select value={current} disabled={disabled} onChange={(e) => onChange(e.target.value === "" ? null : e.target.value)}>
      {node.nullable || current === "" ? <option value="">none</option> : null}
      {options.map((c) => <option key={c} value={c}>{labels[c] ?? c}</option>)}
    </select>
  );
}

function Widget({ path, node, value }: { path: string; node: LeafNode; value: unknown }) {
  const { set, widgets } = useForm();
  const custom = widgets?.[path];
  if (custom) return <>{custom(value, (v) => set(path, v))}</>;
  if (node.secret) return <SecretInput path={path} value={value} />;
  if (node.auto) {
    const isAuto = value === null || value === "auto";
    return (
      <span className="field-row">
        <label><input type="checkbox" checked={isAuto} onChange={(e) => set(path, e.target.checked ? "auto" : node.type === "str" ? "" : 0)} /> auto</label>
        {isAuto ? null : node.type === "int" || node.type === "float"
          ? <NumberInput node={node} value={value} onValue={(v) => set(path, v)} />
          : <input type="text" value={String(value ?? "")} onChange={(e) => set(path, e.target.value)} />}
      </span>
    );
  }
  if (node.type === "bool") {
    return <input type="checkbox" checked={value === true} onChange={(e) => set(path, e.target.checked)} />;
  }
  if (node.choices) return <ChoiceSelect path={path} node={node} value={value} onChange={(v) => set(path, v)} />;
  if (node.type === "int" || node.type === "float") {
    return <NumberInput node={node} value={value} onValue={(v) => set(path, v)} />;
  }
  return (
    <input type="text" value={value === null || value === undefined ? "" : String(value)}
           placeholder={node.nullable ? "none" : ""} onChange={(e) => set(path, e.target.value)} />
  );
}

/** One field: label, the input (or `children` in its place), help, reset and error. */
export function Field({ path, node, children, labelHref }: {
  path: string; node: LeafNode; children?: ReactNode; /** Makes the label a link (e.g. to the provider's docs). */ labelHref?: string;
}) {
  const { draft, effective, values, errors, unset } = useForm();
  const value = shownValue(draft, effective, path, node);
  const changed = path in draft.edits || draft.unsets.includes(path);
  const inFile = setInFile(values, path) && !draft.unsets.includes(path);
  const help = helpFor(path, node);
  return (
    <div className={`field${changed ? " changed" : ""}${errors[path] ? " has-error" : ""}`}>
      <div className="field-label">
        {labelHref
          ? <a className="label-link" href={labelHref} target="_blank" rel="noreferrer" title="Opens the provider's list of voices">{labelFor(path)} ↗</a>
          : <label title={path}>{labelFor(path)}</label>}
        {inFile && !node.secret ? <button type="button" className="link" title="Remove from config.yaml (use the default)" onClick={() => unset(path)}>reset</button> : null}
      </div>
      <div className="field-input">{children ?? <Widget path={path} node={node} value={value} />}</div>
      {help ? <p className="help">{help}</p> : null}
      {errors[path] ? <p className="bad-text small">{errors[path]}</p> : null}
    </div>
  );
}

function Child({ path, node }: { path: string; node: SchemaNode }) {
  if (!isSection(node)) return <Field path={path} node={node} />;
  return path === "sampler.games" ? <GameSections node={node} /> : <Section path={path} node={node} />;
}

/** A section's fields: basic ones first, then the rest folded under "Advanced". */
export function Fields({ path, node }: { path: string; node: SectionNode }) {
  const { extras } = useForm();
  const prefix = path ? `${path}.` : "";
  const entries = Object.entries(node.fields)
    .map(([name, child]) => [`${prefix}${name}`, child] as const)
    .filter(([p]) => !hintFor(p).hidden);
  const order = (child: SchemaNode) => (isSection(child) ? 1 : 0);
  const basic = entries.filter(([p]) => !hintFor(p).advanced).sort(([, a], [, b]) => order(a) - order(b));
  const advanced = entries.filter(([p]) => hintFor(p).advanced).sort(([, a], [, b]) => order(a) - order(b));
  return (
    <>
      {extras?.[path] ?? null}
      {basic.map(([p, child]) => <Child key={p} path={p} node={child} />)}
      {advanced.length ? (
        <details className="advanced">
          <summary>Advanced</summary>
          {advanced.map(([p, child]) => <Child key={p} path={p} node={child} />)}
        </details>
      ) : null}
    </>
  );
}

export function Section({ path, node, title }: { path: string; node: SectionNode; title?: string }) {
  const { draft, effective, set } = useForm();
  const value = shownValue(draft, effective, path, node);
  const enabled = !node.nullable || value !== null;
  const help = helpFor(path, node);
  return (
    <fieldset className="section">
      <legend>
        {title ?? labelFor(path)}
        {node.nullable ? (
          <label className="toggle"><input type="checkbox" checked={enabled} onChange={(e) => set(path, e.target.checked ? {} : null)} /> on</label>
        ) : null}
      </legend>
      {help ? <p className="help">{help}</p> : null}
      {enabled ? <Fields path={path} node={node} /> : null}
    </fieldset>
  );
}

/** The selected game's settings first; the other games folded away. */
function GameSections({ node }: { node: SectionNode }) {
  const { draft, effective, gamesIndex, choiceLabels } = useForm();
  const gameId = shownValue(draft, effective, "sampler.game_id", { type: "str", nullable: false }) as string | undefined;
  const gameName = (gameId && choiceLabels?.["sampler.game_id"]?.[gameId]) || gameId;
  const { current, others } = orderGameSections(Object.keys(node.fields), gameId, gamesIndex);
  if (gameId === "auto") {
    // Any game may be the one that starts, so all their settings apply.
    return (
      <>
        <p className="muted small">The sampler uses the first supported game it finds running, until that game is closed.</p>
        {others.map((name) => <Section key={name} path={`sampler.games.${name}`} node={node.fields[name] as SectionNode} />)}
      </>
    );
  }
  return (
    <>
      {current ? (
        <Section path={`sampler.games.${current}`} node={node.fields[current] as SectionNode} title={`Settings for ${gameName}`} />
      ) : (
        <p className="muted small">{gameName} has no settings of its own.</p>
      )}
      <details className="advanced">
        <summary>Other games</summary>
        {others.map((name) => (
          <Section key={name} path={`sampler.games.${name}`} node={node.fields[name] as SectionNode} />
        ))}
      </details>
    </>
  );
}

/** A top-level section's fields without the fieldset frame (the page shows it as a tab). */
export function SectionBody({ path, node }: { path: string; node: SectionNode }) {
  return <Fields path={path} node={node} />;
}
