// Run one of the engineer's read-only tools and see exactly what it would be told.

import { type FormEvent, useEffect, useState } from "react";
import { api, ApiError } from "../lib/api";
import { label } from "../lib/format";
import { Card, Empty } from "./ui";

interface ToolDef {
  name: string;
  description: string;
  parameters?: { properties?: Record<string, { type?: string; description?: string }> };
}

interface ToolResult { available: boolean; data: unknown; reason: string | null; data_age: number | null }

export function ToolRunner() {
  const [tools, setTools] = useState<ToolDef[]>([]);
  const [name, setName] = useState("");
  const [args, setArgs] = useState<Record<string, string>>({});
  const [result, setResult] = useState<ToolResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.get<{ items: ToolDef[] }>("/api/live/tools").then((r) => {
      setTools(r.items);
      setName((n) => n || r.items[0]?.name || "");
    }).catch((err) => setError(String(err.message ?? err)));
  }, []);

  const tool = tools.find((t) => t.name === name);
  const params = Object.entries(tool?.parameters?.properties ?? {});

  const run = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    const query = new URLSearchParams(Object.entries(args).filter(([k, v]) => v !== "" && params.some(([p]) => p === k)));
    try {
      setResult(await api.get<ToolResult>(`/api/live/tool/${name}${query.size ? `?${query}` : ""}`));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    }
  };

  return (
    <Card title="Engineer's tools">
      {!tools.length ? <Empty>No tools available.</Empty> : (
        <form className="tool-runner" onSubmit={run}>
          <div className="field-row">
            <select value={name} aria-label="Tool" onChange={(e) => { setName(e.target.value); setArgs({}); setResult(null); }}>
              {tools.map((t) => <option key={t.name} value={t.name}>{label(t.name.replace(/^get_/, ""))}</option>)}
            </select>
            {params.map(([p, spec]) => (
              <input key={p} type="text" placeholder={p} title={spec.description} aria-label={p} value={args[p] ?? ""}
                     onChange={(e) => setArgs({ ...args, [p]: e.target.value })} />
            ))}
            <button type="submit">Run</button>
          </div>
          {tool ? <p className="muted small">{tool.description}</p> : null}
        </form>
      )}
      {error ? <p className="error">{error}</p> : null}
      {result ? (
        <pre className="tool-result">{result.available ? JSON.stringify(result.data, null, 2) : `Unavailable: ${result.reason}`}</pre>
      ) : null}
    </Card>
  );
}
