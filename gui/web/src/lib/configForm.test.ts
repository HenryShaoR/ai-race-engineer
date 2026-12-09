import {
  emptyDraft, getPath, isDirty, type LeafNode, movedKeysFix, nodeAt, orderGameSections, parseInput, revertPath,
  type SectionNode, setInFile, setValue, shownValue, tabOf, toRequest, unsetValue,
} from "./configForm";

const port: LeafNode = { type: "int", nullable: false, default: 20777 };
const effective = { sampler: { games: { f1: { udp: { port: 20800 } } } } };

describe("config draft", () => {
  it("shows edits, then defaults for unset keys, then the current value", () => {
    const path = "sampler.games.f1.udp.port";
    expect(shownValue(emptyDraft, effective, path, port)).toBe(20800);
    expect(shownValue(setValue(emptyDraft, path, 1), effective, path, port)).toBe(1);
    expect(shownValue(unsetValue(emptyDraft, "sampler.games.f1"), effective, path, port)).toBe(20777);
  });

  it("set and unset replace each other", () => {
    let draft = unsetValue(emptyDraft, "voice.strategy");
    draft = setValue(draft, "voice.strategy", "realtime");
    expect(toRequest(draft)).toEqual({ set: { "voice.strategy": "realtime" }, unset: [] });
    draft = unsetValue(setValue(draft, "voice.audio.channels", 2), "voice.audio");
    expect(toRequest(draft)).toEqual({ set: { "voice.strategy": "realtime" }, unset: ["voice.audio"] });
    expect(isDirty(emptyDraft)).toBe(false);
  });

  it("reverts one pending change and leaves the rest", () => {
    const draft = unsetValue(setValue(setValue(emptyDraft, "log_level", "DEBUG"), "voice.strategy", "realtime"), "gui.port");
    expect(toRequest(revertPath(draft, "voice.strategy"))).toEqual({ set: { log_level: "DEBUG" }, unset: ["gui.port"] });
    expect(toRequest(revertPath(draft, "gui.port"))).toEqual({ set: { log_level: "DEBUG", "voice.strategy": "realtime" }, unset: [] });
  });

  it("finds a key's schema node and its tab", () => {
    const root: SectionNode = { type: "object", doc: "", fields: {
      log_level: { type: "str", nullable: false }, gui: { type: "object", doc: "", fields: { port: port } },
    } };
    expect(nodeAt(root, "gui.port")).toBe(port);
    expect(nodeAt(root, "gui.nope.deeper")).toBeUndefined();
    expect(tabOf("gui.port")).toBe("gui");
    expect(tabOf("log_level")).toBe("general");
  });

  it("setting a section replaces edits inside it, and shows through to its fields", () => {
    const stt = "voice.turn_based.stt";
    const provider: LeafNode = { type: "str", nullable: false, default: "gemini" };
    let draft = setValue(emptyDraft, `${stt}.model`, "tiny");
    draft = setValue(draft, stt, null);
    expect(toRequest(draft)).toEqual({ set: { [stt]: null }, unset: [] });
    draft = setValue(draft, stt, { provider: "faster_whisper" });
    expect(shownValue(draft, {}, `${stt}.provider`, provider)).toBe("faster_whisper");
    expect(shownValue(draft, {}, `${stt}.model`, { type: "str", nullable: true })).toBeNull();
    draft = setValue(draft, `${stt}.model`, "small");
    expect(toRequest(draft).set).toEqual({ [stt]: { provider: "faster_whisper" }, [`${stt}.model`]: "small" });
  });

  it("knows which keys the file sets", () => {
    expect(setInFile(effective, "sampler.games.f1.udp.port")).toBe(true);
    expect(setInFile(effective, "sampler.games.f1.udp.host")).toBe(false);
    expect(getPath(effective, "sampler.nope.x")).toBeUndefined();
  });

  it("parses numbers strictly", () => {
    expect(parseInput(port, " 20800 ")).toBe(20800);
    expect(parseInput(port, "20.5")).toBeUndefined();
    expect(parseInput(port, "")).toBeUndefined();
    expect(parseInput({ type: "float", nullable: true }, "")).toBeNull();
    expect(parseInput({ type: "str", nullable: false }, "F9")).toBe("F9");
  });

  it("puts the selected game's section first", () => {
    const index = { f1: "f1", f1_25: "f1", acc: "acc", rf2: null };
    expect(orderGameSections(["ac", "acc", "f1", "lmu"], "f1_25", index)).toEqual({ current: "f1", others: ["ac", "acc", "lmu"] });
    expect(orderGameSections(["ac", "acc"], "rf2", index)).toEqual({ current: null, others: ["ac", "acc"] });
  });

  it("builds the fix for keys at their old location", () => {
    const fix = movedKeysFix({ sampler: { udp_host: "0.0.0.0", udp_port: 20800 } });
    expect(fix && toRequest(fix)).toEqual({
      set: { "sampler.games.f1.udp.host": "0.0.0.0", "sampler.games.f1.udp.port": 20800 },
      unset: ["sampler.udp_host", "sampler.udp_port"],
    });
    expect(movedKeysFix({ sampler: {} })).toBeNull();
  });
});
