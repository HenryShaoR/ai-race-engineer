// Renders config sections and fields from the schema; the widget follows each field's node.

import { createContext, useContext, useEffect, useState } from "react";
import {
  type Draft, isSection, isSecretMarker, type LeafNode, orderGameSections, parseInput, type SchemaNode,
  type SectionNode, setInFile, shownValue,
} from "../lib/configForm";

export interface FormContextValue {
  draft: Draft;
  effective: unknown;
  values: unknown;
  errors: Record<string, string>;
  gamesIndex: Record<string, string | null>;
  set: (path: string, value: unknown) => void;
  unset: (path: string) => void;
}

const FormContext = createContext<FormContextValue | null>(null);
export const FormProvider = FormContext.Provider;

function useForm(): FormContextValue {
  const ctx = useContext(FormContext);
  if (!ctx) throw new Error("SchemaForm used outside FormProvider");
  return ctx;
}

export function fieldLabel(name: string): string {
  return name.replace(/_/g, " ").replace(/\b(db|udp|stt|tts|llm|ac|acc|lmu|f1|gui|abs|tc|snr)\b/gi, (m) => m.toUpperCase())
    .replace(/^\w/, (c) => c.toUpperCase());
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

function Widget({ path, node, value }: { path: string; node: LeafNode; value: unknown }) {
  const { set } = useForm();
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
  if (node.choices) {
    const current = value === null || value === undefined ? "" : String(value);
    const options = node.choices.includes(current) || current === "" ? node.choices : [current, ...node.choices];
    return (
      <select value={current} onChange={(e) => set(path, e.target.value === "" ? null : e.target.value)}>
        {node.nullable || current === "" ? <option value="">none</option> : null}
        {options.map((c) => <option key={c} value={c}>{c}</option>)}
      </select>
    );
  }
  if (node.type === "int" || node.type === "float") {
    return <NumberInput node={node} value={value} onValue={(v) => set(path, v)} />;
  }
  return (
    <input type="text" value={value === null || value === undefined ? "" : String(value)}
           placeholder={node.nullable ? "none" : ""} onChange={(e) => set(path, e.target.value)} />
  );
}

function Field({ name, path, node }: { name: string; path: string; node: LeafNode }) {
  const { draft, effective, values, errors, unset } = useForm();
  const value = shownValue(draft, effective, path, node);
  const changed = path in draft.edits || draft.unsets.includes(path);
  const inFile = setInFile(values, path) && !draft.unsets.includes(path);
  return (
    <div className={`field${changed ? " changed" : ""}${errors[path] ? " has-error" : ""}`}>
      <div className="field-label">
        <label title={path}>{fieldLabel(name)}</label>
        {inFile && !node.secret ? <button type="button" className="link" title="Remove from config.yaml (use the default)" onClick={() => unset(path)}>reset</button> : null}
      </div>
      <div className="field-input"><Widget path={path} node={node} value={value} /></div>
      {node.help ? <p className="help">{node.help}</p> : null}
      {errors[path] ? <p className="bad-text small">{errors[path]}</p> : null}
    </div>
  );
}

function Fields({ path, node }: { path: string; node: SectionNode }) {
  const leaves = Object.entries(node.fields).filter(([, child]) => !isSection(child));
  const sections = Object.entries(node.fields).filter(([, child]) => isSection(child));
  return (
    <>
      {leaves.map(([name, child]) => <Field key={name} name={name} path={`${path}${name}`} node={child as LeafNode} />)}
      {sections.map(([name, child]) => (
        `${path}${name}` === "sampler.games"
          ? <GameSections key={name} node={child as SectionNode} />
          : <Section key={name} name={name} path={`${path}${name}`} node={child as SectionNode} />
      ))}
    </>
  );
}

export function Section({ name, path, node, title }: { name: string; path: string; node: SectionNode; title?: string }) {
  const { draft, effective, set } = useForm();
  const value = shownValue(draft, effective, path, node);
  const enabled = !node.nullable || value !== null;
  return (
    <fieldset className="section">
      <legend>
        {title ?? fieldLabel(name)}
        {node.nullable ? (
          <label className="toggle"><input type="checkbox" checked={enabled} onChange={(e) => set(path, e.target.checked ? {} : null)} /> enabled</label>
        ) : null}
      </legend>
      {node.doc ? <p className="help">{node.doc}</p> : null}
      {node.help ? <p className="help">{node.help}</p> : null}
      {enabled ? <Fields path={`${path}.`} node={node} /> : null}
    </fieldset>
  );
}

/** The selected game's settings first; the other games folded away. */
function GameSections({ node }: { node: SectionNode }) {
  const { draft, effective, gamesIndex } = useForm();
  const gameId = shownValue(draft, effective, "sampler.game_id", { type: "str", nullable: false }) as string | undefined;
  const { current, others } = orderGameSections(Object.keys(node.fields), gameId, gamesIndex);
  return (
    <>
      {current ? (
        <Section name={current} path={`sampler.games.${current}`} node={node.fields[current] as SectionNode}
                 title={`Settings for ${gameId}`} />
      ) : (
        <p className="muted small">No game-specific settings for {gameId}.</p>
      )}
      <details className="other-games">
        <summary>Other games ({others.join(", ")})</summary>
        {others.map((name) => (
          <Section key={name} name={name} path={`sampler.games.${name}`} node={node.fields[name] as SectionNode} />
        ))}
      </details>
    </>
  );
}

/** A top-level section's fields without the fieldset frame (the page puts it in a card). */
export function SectionBody({ path, node }: { path: string; node: SectionNode }) {
  return <Fields path={path ? `${path}.` : ""} node={node} />;
}

export type { SchemaNode };
