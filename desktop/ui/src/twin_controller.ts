import { cockpitRefresh, fetchTwinLive, fetchTwinReplay, fetchTwinTimeline } from './api.ts';
import { createTwinPlayback } from './twin_playback.ts';
import { createSimulation } from './what_if_controller.ts';
import type { WhatIfContext } from './what_if_controller.ts';
import type { TwinMode, TwinScreen } from './twin_types.ts';

export function twinSecond(value: string | number): string {
  const ms = typeof value === 'number' ? value * 1000 : Date.parse(value);
  return Number.isFinite(ms) ? new Date(Math.floor(ms / 1000) * 1000).toISOString().replace('.000Z', 'Z') : '';
}

class TwinWorkbench {
  private active = false;
  private revision = 0;
  private state: TwinScreen = { mode: 'live' };
  private url: string;
  private changed: () => void;
  private clock: ReturnType<typeof createTwinPlayback>;
  simulation: ReturnType<typeof createSimulation>;

  constructor(url: string, changed: () => void, context: WhatIfContext) {
    this.url = url; this.changed = changed;
    this.clock = createTwinPlayback(() => this.bounds(), (at, active) => this.state.mode === 'what_if' ?
      this.simulation.seek(at, active) : this.seek(twinSecond(at), active), changed);
    this.simulation = createSimulation(url, changed, () => this.clock.stop(), context);
  }
  get model(): TwinScreen {
    const { playing, speed } = this.clock;
    const whatIf = this.simulating ? this.simulation.model(playing, speed) : undefined;
    return { ...this.state, whatIf, playing, speed };
  }
  get locked() { return this.active && this.state.mode === 'replay'; }
  get simulating() { return this.active && this.state.mode === 'what_if'; }
  private bounds() {
    if (this.simulating) return this.simulation.bounds();
    const { timeline, at } = this.state;
    if (!this.locked || !timeline?.start_at || !timeline.end_at || !at) return;
    return { start: Date.parse(timeline.start_at) / 1000, at: Date.parse(at) / 1000, end: Date.parse(timeline.end_at) / 1000 };
  }
  private failed(id: number, error: unknown) {
    if (id !== this.revision || !this.active) return;
    this.clock.stop();
    this.state.frame = undefined;
    this.state.error = error instanceof Error ? error.message : '孪生数据读取失败。';
    this.changed();
  }
  private readLive = cockpitRefresh(async () => {
    if (!this.active || this.state.mode !== 'live') return;
    const id = this.revision;
    try {
      const frame = await fetchTwinLive(this.url);
      if (id !== this.revision) return;
      if (frame.mode !== 'live' || !frame.state) throw Error('实时投影尚未就绪。');
      this.state.frame = frame; this.state.error = undefined; this.changed();
    } catch (error) { this.failed(id, error); }
  });
  refreshLive() { return this.active && this.state.mode === 'live' ? this.readLive(true) : Promise.resolve(); }
  async seek(value: string, active = () => true) {
    const time = twinSecond(value), timeline = this.state.timeline;
    if (!this.locked || !time || !timeline?.start_at || !timeline.end_at) return;
    if (Date.parse(time) < Date.parse(timeline.start_at) || Date.parse(time) > Date.parse(timeline.end_at)) return;
    const id = ++this.revision;
    try {
      const frame = await fetchTwinReplay(this.url, time);
      if (id !== this.revision || !active()) return;
      if (frame.mode !== 'replay' || !frame.state || Date.parse(frame.at) !== Date.parse(time)) throw Error('返回的历史时点与所选时间不一致。');
      Object.assign(this.state, { at: time, frame, error: undefined });
      this.changed();
    } catch (error) { if (active()) this.failed(id, error); }
  }
  async select(mode: TwinMode) {
    this.leave(); this.active = true;
    const id = this.revision;
    this.state = { mode };
    if (mode === 'what_if') return this.simulation.enter();
    this.changed();
    if (mode === 'live') return this.refreshLive();
    try {
      const timeline = await fetchTwinTimeline(this.url);
      if (id !== this.revision) return;
      this.state.timeline = timeline;
      if (timeline.end_at) await this.seek(timeline.end_at);
      else this.changed();
    } catch (error) { this.failed(id, error); }
  }
  leave() { this.active = false; this.revision++; this.clock.reset(); this.simulation.leave(); }
  play() { return this.clock.toggle(); }
  pause() { this.clock.stop(); this.changed(); }
  speed(value: number) {
    if ((this.simulating ? [1, 10, 60] : [1, 5, 20]).includes(value)) this.clock.setSpeed(value);
  }
  page(group: string, index: number) {
    if (!Number.isInteger(index) || index < 0) return;
    if (group === 'units') this.state.unitPage = index;
    if (group === 'assemblies') this.state.assemblyPage = index;
    this.changed();
  }
}

export function createTwinController(url: string, changed: () => void, context: WhatIfContext = {
  tickets: () => [], candidate: () => null, open: () => {},
}) {
  return new TwinWorkbench(url, changed, context);
}
