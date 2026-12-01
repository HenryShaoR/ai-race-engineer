import { mixedCompounds } from "./tyres";
import type { TyreCorner, TyresDomain } from "./types";

const corner = (compound: string | null): TyreCorner => ({
  wear_pct: null, surface_temp_c: null, inner_temp_c: null, pressure_psi: null, brake_temp_c: null, compound,
});
const tyres = (fl: string | null, fr: string | null, rl: string | null, rr: string | null): TyresDomain => ({
  compound: null, visual_compound: null, age_laps: null, fl: corner(fl), fr: corner(fr), rl: corner(rl), rr: corner(rr),
});

describe("mixed tyre compounds", () => {
  it("labels each corner only when they differ", () => {
    expect(mixedCompounds(tyres("Soft", "Soft", "Soft", "Soft"))).toBeNull();
    expect(mixedCompounds(tyres("Soft", null, "Soft", null))).toBeNull(); // unknown corners agree with anything
    expect(mixedCompounds(tyres(null, null, null, null))).toBeNull();
    expect(mixedCompounds(null)).toBeNull();
    expect(mixedCompounds(tyres("Soft", "Soft", "Medium", "Medium"))).toEqual({ fl: "Soft", fr: "Soft", rl: "Medium", rr: "Medium" });
    expect(mixedCompounds(tyres("Soft", null, "Hard", "Soft"))).toEqual({ fl: "Soft", fr: null, rl: "Hard", rr: "Soft" });
  });
});
