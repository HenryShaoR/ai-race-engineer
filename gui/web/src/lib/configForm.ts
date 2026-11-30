// The config editor's model, kept free of React so it can be tested on its own.
// Values are addressed by dotted paths ("sampler.games.f1.udp.port"). Pending changes are
// `edits` (path -> new value) and `unsets` (paths to remove from config.yaml, i.e. back to
// the default). Saving sends {set: edits, unset: [...unsets]}.

export type LeafType = "bool" | "int" | "float" | "str" | "path";

export interface LeafNode {
  type: LeafType;
  nullable: boolean;
  default?: unknown;
  secret?: boolean;
  auto?: boolean;
  choices?: string[];
  help?: string;
}

export interface SectionNode {
  type: "object";
  doc: string;
  fields: Record<string, SchemaNode>;
  nullable?: boolean;
  default_null?: boolean;
  help?: string;
}

export type SchemaNode = LeafNode | SectionNode;

export interface ConfigSchema extends SectionNode {
  games_index: Record<string, string | null>;
}

export interface SecretMarker {
  __secret__: true;
  set: boolean;
}

export function isSection(node: SchemaNode): node is SectionNode {
  return node.type === "object";
}

export function isSecretMarker(value: unknown): value is SecretMarker {
  return typeof value === "object" && value !== null && (value as SecretMarker).__secret__ === true;
}

export function getPath(data: unknown, path: string): unknown {
  let node: unknown = data;
  for (const key of path.split(".")) {
    if (typeof node !== "object" || node === null || !(key in node)) return undefined;
    node = (node as Record<string, unknown>)[key];
  }
  return node;
}

export interface Draft {
  edits: Record<string, unknown>;
  unsets: string[];
}

export const emptyDraft: Draft = { edits: {}, unsets: [] };

const within = (p: string, path: string) => p === path || p.startsWith(`${path}.`);

/** Set a value. It replaces pending edits and unsets of the key and of keys inside it (setting a
 *  section to null or {} means exactly that section, not one merged with older edits below it). */
export function setValue(draft: Draft, path: string, value: unknown): Draft {
  const edits = Object.fromEntries(Object.entries(draft.edits).filter(([p]) => !within(p, path) || p === path));
  edits[path] = value;
  return { edits, unsets: draft.unsets.filter((p) => !within(p, path)) };
}

/** Back to the default: drop pending edits at or below `path` and remove it from the file. */
export function unsetValue(draft: Draft, path: string): Draft {
  const edits = Object.fromEntries(
    Object.entries(draft.edits).filter(([p]) => p !== path && !p.startsWith(`${path}.`)),
  );
  return { edits, unsets: draft.unsets.includes(path) ? draft.unsets : [...draft.unsets, path] };
}

/** Forget the pending change to exactly this key (an edit or an unset), keeping the others. */
export function revertPath(draft: Draft, path: string): Draft {
  const edits = Object.fromEntries(Object.entries(draft.edits).filter(([p]) => p !== path));
  return { edits, unsets: draft.unsets.filter((p) => p !== path) };
}

/** The schema node at a dotted path, if there is one. */
export function nodeAt(root: SectionNode, path: string): SchemaNode | undefined {
  let node: SchemaNode | undefined = root;
  for (const key of path.split(".")) node = node && isSection(node) ? node.fields[key] : undefined;
  return node;
}

/** The config page tab a key is edited on: its top-level section, or "general" for top-level keys. */
export function tabOf(path: string): string {
  return path.includes(".") ? path.split(".")[0] : "general";
}

export function isDirty(draft: Draft): boolean {
  return Object.keys(draft.edits).length > 0 || draft.unsets.length > 0;
}

export function toRequest(draft: Draft): { set: Record<string, unknown>; unset: string[] } {
  return { set: draft.edits, unset: draft.unsets };
}

/** What a field shows: a pending edit, else the default if it is being unset, else the current value. */
export function shownValue(draft: Draft, effective: unknown, path: string, node: SchemaNode): unknown {
  if (path in draft.edits) return draft.edits[path];
  // A pending edit of an enclosing section (e.g. a pipeline stage switched on as {provider: ...}).
  const parts = path.split(".");
  for (let i = parts.length - 1; i > 0; i--) {
    const ancestor = parts.slice(0, i).join(".");
    if (ancestor in draft.edits) {
      const inner = getPath(draft.edits[ancestor], parts.slice(i).join("."));
      return inner === undefined ? (isSection(node) ? null : node.default ?? null) : inner;
    }
  }
  if (draft.unsets.some((p) => p === path || path.startsWith(`${p}.`))) {
    return isSection(node) ? (node.default_null ? null : {}) : node.default ?? null;
  }
  return getPath(effective, path);
}

/** Whether config.yaml sets this key itself (vs. using the built-in default). */
export function setInFile(values: unknown, path: string): boolean {
  return getPath(values, path) !== undefined;
}

/** Parse what was typed into a field into the value to save; null means "not a valid number". */
export function parseInput(node: LeafNode, text: string): unknown {
  if (node.type === "int" || node.type === "float") {
    const trimmed = text.trim();
    if (trimmed === "") return node.nullable ? null : undefined;
    const num = Number(trimmed);
    if (!Number.isFinite(num) || (node.type === "int" && !Number.isInteger(num))) return undefined;
    return num;
  }
  return text;
}

/** The game section for the selected game first, then the others. */
export function orderGameSections(
  sections: string[], gameId: string | undefined, gamesIndex: Record<string, string | null>,
): { current: string | null; others: string[] } {
  const current = gameId ? gamesIndex[gameId] ?? null : null;
  return { current: current && sections.includes(current) ? current : null, others: sections.filter((s) => s !== current) };
}

/** The edit that moves keys a config.yaml still has at an old location to where they live now. */
export function movedKeysFix(values: unknown): Draft | null {
  const moves: [string, string][] = [
    ["sampler.udp_host", "sampler.games.f1.udp.host"],
    ["sampler.udp_port", "sampler.games.f1.udp.port"],
  ];
  let draft = emptyDraft;
  for (const [from, to] of moves) {
    const value = getPath(values, from);
    if (value === undefined) continue;
    draft = unsetValue(setValue(draft, to, value), from);
  }
  return isDirty(draft) ? draft : null;
}
