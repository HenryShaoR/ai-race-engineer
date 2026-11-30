import { Ring } from "./ring";

describe("Ring", () => {
  it("returns points in time order and drops the oldest when full", () => {
    const ring = new Ring(3, 1);
    for (let i = 1; i <= 5; i++) ring.push(i, i * 10);
    expect(ring.length).toBe(3);
    expect(ring.columns()).toEqual([[3, 4, 5], [30, 40, 50]]);
  });

  it("turns missing values into gaps and ignores points older than the last", () => {
    const ring = new Ring(4, 2);
    ring.push(1, 100, null);
    ring.push(2, undefined, 7000);
    ring.push(1.5, 1, 1);
    expect(ring.columns()).toEqual([[1, 2], [100, null], [null, 7000]]);
  });

  it("clears", () => {
    const ring = new Ring(2, 1);
    ring.push(1, 1);
    ring.clear();
    expect(ring.columns()).toEqual([[], []]);
  });
});
