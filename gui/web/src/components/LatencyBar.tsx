// Where a radio turn's time went, as one bar split into stages. Every figure the voice pipelines
// record is measured from the start of the turn, except tool time (a total), shown alongside.

export interface Stage {
  label: string;
  from: number;
  to: number;
  color: string;
}

/** The turn's stages in order: hearing the driver, thinking, starting to speak, speaking. */
export function latencyStages(latency: Record<string, number>): Stage[] {
  const stt = latency.stt_ms;
  const think = latency.llm_first_token_ms;
  const audio = latency.first_audio_ms;
  const total = latency.total_ms;
  const stages: Stage[] = [];
  let at = 0;
  const add = (label: string, end: number | undefined, color: string) => {
    if (end === undefined || end <= at) return;
    stages.push({ label, from: at, to: end, color });
    at = end;
  };
  add("Speech to text", stt, "var(--series-3)");
  add("Thinking (to the reply's first word)", think, "var(--series-1)");
  add("Voice (to the first sound)", audio, "var(--series-2)");
  add("Speaking", total, "var(--border)");
  return stages;
}

const ms = (v: number) => (v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`);

export function LatencyBar({ latency }: { latency: Record<string, number> }) {
  const stages = latencyStages(latency);
  if (!stages.length) return null;
  const end = stages[stages.length - 1].to;
  const facts = [
    latency.first_audio_ms !== undefined ? `first sound ${ms(latency.first_audio_ms)}` : null,
    latency.total_ms !== undefined ? `total ${ms(latency.total_ms)}` : null,
    latency.tool_ms ? `tools ${ms(latency.tool_ms)}` : null,
  ].filter(Boolean);
  return (
    <div className="latency" aria-label="Latency">
      <div className="latency-bar">
        {stages.map((s) => (
          <span key={s.label} title={`${s.label}: ${ms(s.to - s.from)}`}
                style={{ left: `${(s.from / end) * 100}%`, width: `${((s.to - s.from) / end) * 100}%`, background: s.color }} />
        ))}
      </div>
      <span className="muted small">{facts.join(" · ")}</span>
    </div>
  );
}
