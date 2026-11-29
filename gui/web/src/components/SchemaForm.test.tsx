import { fireEvent, render, screen } from "@testing-library/react";
import { emptyDraft, type SectionNode } from "../lib/configForm";
import { FormProvider, type FormContextValue, SectionBody } from "./SchemaForm";

const sampler: SectionNode = {
  type: "object", doc: "", fields: {
    game_id: { type: "str", nullable: false, default: "f1", choices: ["acc", "f1", "f1_25"] },
    tick_hz: { type: "float", nullable: false, default: 20 },
    games: { type: "object", doc: "", fields: {
      acc: { type: "object", doc: "", fields: {
        broadcast: { type: "object", doc: "", fields: {
          password: { type: "str", nullable: true, secret: true, auto: true },
          port: { type: "int", nullable: true, auto: true },
        } },
      } },
      f1: { type: "object", doc: "", fields: {
        udp: { type: "object", doc: "", fields: { port: { type: "int", nullable: false, default: 20777, help: "UDP listen port" } } },
      } },
    } },
  },
};

function renderForm(overrides: Partial<FormContextValue> = {}) {
  const set = vi.fn();
  const unset = vi.fn();
  const ctx: FormContextValue = {
    draft: emptyDraft,
    effective: { sampler: { game_id: "f1_25", tick_hz: 20, games: { acc: { broadcast: { password: { __secret__: true, set: true }, port: null } }, f1: { udp: { port: 20777 } } } } },
    values: { sampler: { game_id: "f1_25" } },
    errors: {},
    gamesIndex: { f1_25: "f1", acc: "acc", f1: "f1" },
    set, unset, ...overrides,
  };
  render(<FormProvider value={ctx}><SectionBody path="sampler" node={sampler} /></FormProvider>);
  return { set, unset };
}

describe("SchemaForm", () => {
  it("uses a select for choices and edits through set()", () => {
    const { set } = renderForm();
    const select = screen.getByDisplayValue("f1_25");
    fireEvent.change(select, { target: { value: "acc" } });
    expect(set).toHaveBeenCalledWith("sampler.game_id", "acc");
  });

  it("shows the selected game's section first, with its help", () => {
    renderForm();
    expect(screen.getByText("Settings for f1_25")).toBeTruthy();
    expect(screen.getByText("UDP listen port")).toBeTruthy();
    expect(screen.getByText(/Other games \(acc\)/)).toBeTruthy();
  });

  it("parses numbers and never shows a stored secret", () => {
    const { set } = renderForm();
    fireEvent.change(screen.getByDisplayValue("20777"), { target: { value: "20800" } });
    expect(set).toHaveBeenCalledWith("sampler.games.f1.udp.port", 20800);
    const secret = screen.getByPlaceholderText("Saved (type to replace)") as HTMLInputElement;
    expect(secret.type).toBe("password");
    expect(secret.value).toBe("");
  });

  it("offers reset for keys the file sets, and shows errors", () => {
    const { unset } = renderForm({ errors: { "sampler.tick_hz": "must be positive" } });
    fireEvent.click(screen.getByText("reset"));
    expect(unset).toHaveBeenCalledWith("sampler.game_id");
    expect(screen.getByText("must be positive")).toBeTruthy();
  });
});
