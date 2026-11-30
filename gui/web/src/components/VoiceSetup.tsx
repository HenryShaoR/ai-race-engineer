// Push-to-talk bindings (press to bind) and audio device pickers, for the Voice settings.
// Binding runs racing-ptt on the host, which waits for the press and saves it to config.yaml.

import { useEffect, useState } from "react";
import { api } from "../lib/api";
import { shownValue } from "../lib/configForm";
import { useForm } from "./SchemaForm";

export interface Devices {
  wheels: { guid: string; name: string; num_buttons: number }[];
  audio_inputs: { index: number; name: string }[];
  audio_outputs: { index: number; name: string }[];
}

let devicesCache: Promise<Devices> | null = null;

/** Device names as Windows reports them, minus stray control characters. */
export function cleanName(name: string): string {
  // eslint-disable-next-line no-control-regex
  return name.replace(/[\u0000-\u001f\u007f-\u009f]/g, "").trim();
}

export function useDevices(): { devices: Devices | null; error: string | null } {
  const [devices, setDevices] = useState<Devices | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    devicesCache ??= api.get<Devices>("/api/voice/devices");
    devicesCache.then((d) => alive && setDevices(d)).catch((err) => {
      devicesCache = null;
      if (alive) setError(err instanceof Error ? err.message : String(err));
    });
    return () => { alive = false; };
  }, []);
  return { devices, error };
}

const str = { type: "str" as const, nullable: true };

function BindRow({ title, value, target, onBound, onClear }: {
  title: string; value: string | null; target: "keyboard" | "wheel"; onBound: () => void; onClear?: () => void;
}) {
  const [waiting, setWaiting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const bind = async () => {
    setWaiting(true);
    setError(null);
    try {
      await api.post("/api/voice/bind", { target });
      onBound();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setWaiting(false);
    }
  };
  return (
    <div className="field bind-row">
      <div className="field-label"><label>{title}</label></div>
      <div className="field-input field-row">
        {waiting ? <span className="warn-text">{target === "keyboard" ? "Press the key…" : "Press the wheel button…"}</span>
          : value ? <kbd>{value}</kbd> : <span className="muted">Not set</span>}
        <button type="button" disabled={waiting} onClick={bind}>{value ? "Change" : "Set"}</button>
        {value && onClear && !waiting ? <button type="button" className="link" onClick={onClear}>clear</button> : null}
      </div>
      {error ? <p className="bad-text small">{error}</p> : null}
    </div>
  );
}

/** The push-to-talk key and wheel button, each bound by pressing it. */
export function PttBindings({ onBound }: { onBound: () => void }) {
  const { draft, effective, set } = useForm();
  const { devices } = useDevices();
  const get = (key: string) => shownValue(draft, effective, `voice.push_to_talk.${key}`, str);
  const source = String(get("source") ?? "none");
  const key = get("key_binding") as string | null;
  const guid = get("wheel_device") as string | null;
  const button = get("wheel_button") as number | null;
  const wheel = devices?.wheels.find((w) => w.guid === guid || w.name.toLowerCase().includes(String(guid).toLowerCase()));
  const wheelText = guid && button ? `${wheel ? cleanName(wheel.name) : guid} · button ${button}` : null;
  if (source === "none") return <p className="muted small">Always on: the microphone is open the whole time.</p>;
  return (
    <>
      {source === "keyboard" || source === "both"
        ? <BindRow title="Keyboard key" value={key} target="keyboard" onBound={onBound} /> : null}
      {source === "wheel" || source === "both" ? (
        <BindRow title="Wheel button" value={wheelText} target="wheel" onBound={onBound}
                 onClear={() => { set("voice.push_to_talk.wheel_device", null); set("voice.push_to_talk.wheel_button", null); }} />
      ) : null}
    </>
  );
}

/** A picker for an audio device: "default", the devices found, or whatever the config names. */
export function DeviceSelect({ kind, value, onChange }: {
  kind: "audio_inputs" | "audio_outputs"; value: unknown; onChange: (v: string) => void;
}) {
  const { devices, error } = useDevices();
  const current = value === null || value === undefined ? "default" : String(value);
  const names = (devices?.[kind] ?? []).map((d) => cleanName(d.name));
  const options = ["default", ...names.filter((n) => n !== "default")];
  if (!options.includes(current)) options.push(current);
  return (
    <span className="field-row">
      <select value={current} onChange={(e) => onChange(e.target.value)}>
        {options.map((name) => <option key={name} value={name}>{name === "default" ? "System default" : name}</option>)}
      </select>
      {error ? <span className="muted small">(devices unavailable)</span> : null}
    </span>
  );
}
