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

/** Set a value: it replaces any pending unset of the same key or of a key inside it. */
export function setValue(draft: Draft, path: string, value: unknown): Draft {
  return {
    edits: { ...draft.edits, [path]: value },
    unsets: draft.unsets.filter((p) => p !== path && !p.startsWith(`${path}.`)),
  };
}

/** Back to the default: drop pending edits at or below `path` and remove it from the file. */
export function unsetValue(draft: Draft, path: string): Draft {
  const edits = Object.fromEntries(
    Object.entries(draft.edits).filter(([p]) => p !== path && !p.startsWith(`${path}.`)),
  );
  return { edits, unsets: draft.unsets.includes(path) ? draft.unsets : [...draft.unsets, path] };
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
