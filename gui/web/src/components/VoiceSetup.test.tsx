import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { emptyDraft } from "../lib/configForm";
import { FormProvider, type FormContextValue } from "./SchemaForm";
import { cleanName, PttBindings } from "./VoiceSetup";

function renderBindings(ptt: Record<string, unknown>, set = vi.fn()) {
  const ctx: FormContextValue = {
    draft: emptyDraft, effective: { voice: { push_to_talk: ptt } }, values: {}, errors: {}, gamesIndex: {},
    set, unset: vi.fn(),
  };
  const onBound = vi.fn();
  render(<FormProvider value={ctx}><PttBindings onBound={onBound} /></FormProvider>);
  return { onBound, set };
}

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (url: string) => {
    const body = url.endsWith("/devices")
      ? { wheels: [{ guid: "0004346e-0000", name: "MOZA R5 Base\u0090", num_buttons: 32 }], audio_inputs: [], audio_outputs: [] }
      : { kind: "keyboard", key_binding: "F10" };
    return new Response(JSON.stringify(body), { status: 200 });
  });
  vi.stubGlobal("fetch", fetchMock);
});

describe("PttBindings", () => {
  it("shows the key and the wheel button by name, not the raw fields", async () => {
    renderBindings({ source: "both", key_binding: "SPACE", wheel_device: "0004346e-0000", wheel_button: 22 });
    expect(screen.getByText("SPACE")).toBeTruthy();
    await waitFor(() => expect(screen.getByText("MOZA R5 Base · button 22")).toBeTruthy());
    expect(screen.queryByText(/wheel device/i)).toBeNull();
  });

  it("binds by pressing, then tells the page to re-read the config", async () => {
    const { onBound } = renderBindings({ source: "keyboard", key_binding: "SPACE" });
    fireEvent.click(screen.getByText("Change"));
    expect(screen.getByText("Press the key…")).toBeTruthy();
    await waitFor(() => expect(onBound).toHaveBeenCalled());
    const call = fetchMock.mock.calls.find(([url]) => url === "/api/voice/bind");
    expect(JSON.parse(call?.[1].body)).toEqual({ target: "keyboard" });
    expect(screen.queryByText("Wheel button")).toBeNull(); // keyboard only
  });

  it("clearing the wheel unsets both of its fields", () => {
    const { set } = renderBindings({ source: "wheel", wheel_device: "g", wheel_button: 3 });
    fireEvent.click(screen.getByText("clear"));
    expect(set).toHaveBeenCalledWith("voice.push_to_talk.wheel_device", null);
    expect(set).toHaveBeenCalledWith("voice.push_to_talk.wheel_button", null);
  });

  it("says when the microphone is always on", () => {
    renderBindings({ source: "none" });
    expect(screen.getByText(/Always on/)).toBeTruthy();
  });
});

it("cleans device names", () => {
  expect(cleanName("MOZA R5 Base\u0090 ")).toBe("MOZA R5 Base");
  expect(cleanName("麦克风阵列 (Realtek(R) Audio)")).toBe("麦克风阵列 (Realtek(R) Audio)");
});
