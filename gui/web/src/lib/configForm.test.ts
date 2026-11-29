import {
  emptyDraft, getPath, isDirty, type LeafNode, movedKeysFix, orderGameSections, parseInput, setInFile, setValue,
  shownValue, toRequest, unsetValue,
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
