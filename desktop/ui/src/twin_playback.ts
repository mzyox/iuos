interface PlaybackRange { start: number; end: number; at: number }
type FrameReader = (at: number, active: () => boolean) => Promise<void>;

class TwinPlayback {
  private bounds: () => PlaybackRange | undefined;
  private seek: FrameReader;
  private changed: () => void;
  private timer?: ReturnType<typeof setTimeout>;
  private pending?: Promise<void>;
  private generation = 0;
  private anchorTime = 0;
  private anchorPosition = 0;
  playing = false;
  speed = 1;

  constructor(bounds: () => PlaybackRange | undefined, seek: FrameReader, changed: () => void) {
    this.bounds = bounds; this.seek = seek; this.changed = changed;
  }
  stop() {
    clearTimeout(this.timer); this.generation++; this.playing = false;
  }
  reset() { this.stop(); this.speed = 1; }
  private position(now: number) {
    return this.anchorPosition + (now - this.anchorTime) * this.speed / 1000;
  }
  setSpeed(next: number) {
    const now = performance.now();
    if (this.playing) { this.anchorPosition = this.position(now); this.anchorTime = now; }
    this.speed = next; this.changed();
  }
  private async read(at: number, id: number) {
    const request = this.seek(at, () => this.generation === id);
    this.pending = request;
    try { await request; }
    finally { if (this.pending === request) this.pending = undefined; }
  }
  private schedule(id: number, due: number) {
    if (id !== this.generation) return;
    this.timer = setTimeout(() => this.advance(id), Math.max(0, Math.ceil(due - performance.now())));
  }
  private async advance(id: number) {
    if (this.pending) await this.pending;
    if (id !== this.generation) return;
    const range = this.bounds(), now = performance.now();
    if (!range) { this.stop(); this.changed(); return; }
    const target = Math.min(range.end, Math.floor(this.position(now)));
    if (target !== range.at) await this.read(target, id);
    if (id !== this.generation) return;
    if (target === range.end) { this.stop(); this.changed(); }
    else this.schedule(id, now + 1000);
  }
  async toggle() {
    if (this.playing) { this.stop(); this.changed(); return; }
    const range = this.bounds();
    if (!range || range.start >= range.end) return;
    const id = ++this.generation, restart = range.at >= range.end;
    this.anchorPosition = restart ? range.start : range.at;
    this.anchorTime = performance.now();
    const firstTick = this.anchorTime + 1000;
    this.playing = true; this.changed();
    if (restart) {
      if (this.pending) await this.pending;
      if (id !== this.generation) return;
      await this.read(range.start, id);
    }
    this.schedule(id, firstTick);
  }
}

export function createTwinPlayback(bounds: () => PlaybackRange | undefined, seek: FrameReader, changed: () => void) {
  return new TwinPlayback(bounds, seek, changed);
}
