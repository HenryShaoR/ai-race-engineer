// Fixed-size columnar ring buffers for uPlot: one x column (seconds) and N y columns.
// `columns()` returns plain arrays in time order, ready for `uplot.setData`.

export class Ring {
  private readonly x: Float64Array;
  private readonly ys: Float64Array[];
  private start = 0;
  private count = 0;

  constructor(readonly capacity: number, readonly series: number) {
    this.x = new Float64Array(capacity);
    this.ys = Array.from({ length: series }, () => new Float64Array(capacity));
  }

  get length(): number {
    return this.count;
  }

  /** Append a point; `null` y values become gaps. Points older than the last one are ignored. */
  push(x: number, ...values: (number | null | undefined)[]): void {
    if (this.count > 0 && x < this.lastX()) return;
    const idx = (this.start + this.count) % this.capacity;
    this.x[idx] = x;
    for (let s = 0; s < this.series; s++) {
      const v = values[s];
      this.ys[s][idx] = v === null || v === undefined ? NaN : v;
    }
    if (this.count < this.capacity) this.count++;
    else this.start = (this.start + 1) % this.capacity;
  }

  lastX(): number {
    return this.x[(this.start + this.count - 1) % this.capacity];
  }

  clear(): void {
    this.start = 0;
    this.count = 0;
  }

  /** Columns in time order; NaN gaps are returned as null (what uPlot expects). */
  columns(): [number[], ...(number | null)[][]] {
    const xs: number[] = new Array(this.count);
    const ys: (number | null)[][] = this.ys.map(() => new Array(this.count));
    for (let i = 0; i < this.count; i++) {
      const idx = (this.start + i) % this.capacity;
      xs[i] = this.x[idx];
      for (let s = 0; s < this.series; s++) {
        const v = this.ys[s][idx];
        ys[s][i] = Number.isNaN(v) ? null : v;
      }
    }
    return [xs, ...ys];
  }
}
