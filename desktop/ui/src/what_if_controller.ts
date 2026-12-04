import { createWhatIfRun, fetchWhatIfFrame, fetchWhatIfRun, fetchWhatIfRuns } from './api.ts';
import { isExpired } from './render_cockpit.ts';
import type { ApprovalTicket } from './types.ts';
import type { WhatIfDraft, WhatIfFrame, WhatIfPlan, WhatIfRun, WhatIfScreen, WhatIfSummary } from './what_if_types.ts';

export interface WhatIfContext {
  tickets: () => ApprovalTicket[];
  candidate: () => { plan_id: string; snapshot_id?: string } | null | undefined;
  open: (ticket: ApprovalTicket) => void;
  refresh?: () => Promise<void>;
}

function simulationAssumptions(draft: WhatIfDraft) {
  const assumptions: Record<string, unknown> = {};
  for (const key of ['ad_hoc_unavailable_windows', 'material_delays'] as const) {
    const raw = draft[key]?.trim();
    if (!raw) continue;
    let value: unknown;
    try { value = JSON.parse(raw); } catch { throw Error('扰动假设需要有效的 JSON。'); }
    if (!value || typeof value !== 'object' || (key === 'ad_hoc_unavailable_windows' && !Array.isArray(value))) {
      throw Error(key === 'material_delays' ? '物料晚到需要列表或物料延迟映射。' : '设备停机窗需要 JSON 列表。');
    }
    assumptions[key] = value;
  }
  const horizon = draft.horizon_s?.trim();
  if (horizon) {
    if (!/^\d+$/.test(horizon) || !Number.isSafeInteger(Number(horizon))) throw Error('预演时长需要非负整数秒。');
    assumptions.horizon_s = Number(horizon);
  }
  return assumptions;
}

function simulationError(error: unknown): string {
  return error instanceof Error ? error.message : '排程预演数据读取失败。';
}

class SimulationController {
  url: string;
  changed: () => void;
  pause: () => void;
  context: WhatIfContext;
  active = false;
  revision = 0;
  private frameRevision = 0;
  private frontier = 0;
  private current = false;
  private checking?: Promise<void>;
  private state: WhatIfScreen = this.empty();

  constructor(url: string, changed: () => void, pause: () => void, context: WhatIfContext) {
    this.url = url; this.changed = changed; this.pause = pause; this.context = context;
  }
  private empty(): WhatIfScreen {
    return { runs: [], plans: [], offset: 0, playing: false, speed: 1, handoffReason: '', draft: {} };
  }
  private tickets() {
    return this.context.tickets().filter((t) => t.status === 'pending' && !isExpired(t));
  }
  private plans() {
    const plans = new Map<string, WhatIfPlan>();
    for (const item of this.tickets()) {
      if (item.plan_id && item.snapshot_id) plans.set(item.plan_id, { plan_id: item.plan_id, snapshot_id: item.snapshot_id,
        label: '待签批' });
    }
    const latest = this.context.candidate();
    if (latest?.plan_id && latest.snapshot_id && !plans.has(latest.plan_id)) {
      plans.set(latest.plan_id, { plan_id: latest.plan_id, snapshot_id: latest.snapshot_id, label: '最新候选' });
    }
    return [...plans.values()];
  }
  private reason() {
    const run = this.state.run;
    if (!this.active || !run) return '请先选择预演会话。';
    if (run.stale_simulation || run.status === 'STALE_SIMULATION') return '现场已变更，请重新排程并预演后再签批。';
    if (!this.current || run.status !== 'READY' || run.stale_simulation !== false) return '尚未核实当前现场状态，暂时无法签批。';
    return this.matching() ? '' : '没有计划和快照均匹配的待签批审批单。';
  }
  private matching() {
    const run = this.state.run;
    return run?.plan_id && run.snapshot_id ? this.tickets().find((t) =>
      t.plan_id === run.plan_id && t.snapshot_id === run.snapshot_id) : undefined;
  }
  eligible(ticket?: ApprovalTicket) {
    return !!ticket && !this.reason() && this.matching()?.approval_id === ticket.approval_id;
  }
  async approve() {
    const ticket = this.matching(), revision = this.revision;
    if (!this.eligible(ticket)) return;
    await this.refreshStatus();
    if (ticket && revision === this.revision && this.eligible(ticket)) this.context.open(ticket);
  }
  model(playing: boolean, speed: number): WhatIfScreen {
    return { ...this.state, plans: this.plans(), handoffReason: this.reason(), playing, speed };
  }
  draft(value: WhatIfDraft) { this.state.draft = value; }
  leave() {
    this.active = false; this.revision++; this.current = false; this.checking = undefined;
  }
  async enter() {
    this.leave(); this.active = true; this.state = this.empty();
    const revision = this.revision;
    this.changed();
    const context = this.context.refresh?.();
    try {
      const runs = await fetchWhatIfRuns(this.url);
      if (revision !== this.revision) return;
      this.state.runs = runs;
      if (runs[0]) await this.select(runs[0].run_id);
      else this.changed();
    } catch (error) { this.fail(revision, error); }
    await context;
  }
  private fail(revision: number, error: unknown) {
    if (revision !== this.revision) return;
    this.pause(); this.state.error = simulationError(error); this.changed();
  }
  private begin(id?: string) {
    this.pause(); this.current = false; this.checking = undefined;
    Object.assign(this.state, { run: undefined, frame: undefined, offset: 0, busy: !id, selectedRunId: id, error: undefined });
    this.changed();
    return ++this.revision;
  }
  async select(id: string) {
    if (!this.active || !id) return;
    const revision = this.begin(id), frontier = this.frontier;
    try { await this.install(await fetchWhatIfRun(this.url, id), revision, frontier, id); }
    catch (error) { this.fail(revision, error); }
  }
  async create() {
    if (!this.active || this.state.busy) return;
    const draft = this.state.draft ?? {}, plans = this.plans();
    const plan = plans.find((p) => p.plan_id === (draft.plan_id || plans[0]?.plan_id));
    if (!plan) { this.fail(this.revision, Error('请选择可用的候选计划。')); return; }
    let assumptions;
    try { assumptions = simulationAssumptions(draft); } catch (error) { this.fail(this.revision, error); return; }
    const revision = this.begin(), frontier = this.frontier;
    try {
      const run = await createWhatIfRun(this.url, plan.plan_id, plan.snapshot_id, assumptions);
      if (run.plan_id !== plan.plan_id || run.snapshot_id !== plan.snapshot_id) throw Error('预演返回了不同的计划或快照。');
      await this.install(run, revision, frontier);
    } catch (error) { this.fail(revision, error); }
    finally { if (revision === this.revision) { this.state.busy = false; this.changed(); } }
  }
  private async install(run: WhatIfRun, revision: number, frontier: number, expected?: string) {
    if (revision !== this.revision) return;
    if (!run.run_id || (expected && run.run_id !== expected) || run.mode !== 'what_if' || run.evidence_kind !== 'simulated' ||
        !Number.isSafeInteger(run.timeline?.end_s) || run.timeline.end_s < 0) throw Error('预演会话数据无效。');
    this.state.selectedRunId = run.run_id;
    this.state.runs = [run, ...this.state.runs.filter((r) => r.run_id !== run.run_id)];
    this.state.run = run; this.current = this.frontier === frontier;
    this.changed();
    await Promise.all([this.seek(0), this.current ? undefined : this.refreshStatus()]);
  }
  private acceptDrift(other: WhatIfSummary) {
    if (!this.state.run || !(other.stale_simulation || other.status === 'STALE_SIMULATION')) return;
    this.state.run = { ...this.state.run, status: 'STALE_SIMULATION', stale_simulation: true, stale_reasons: other.stale_reasons };
  }
  refreshStatus() {
    if (!this.active) return Promise.resolve();
    this.frontier++;
    if (!this.state.run) return Promise.resolve();
    this.current = false; this.changed();
    if (!this.checking) {
      const revision = this.revision;
      this.checking = this.check(revision, this.state.run).finally(() => {
        if (this.revision === revision) this.checking = undefined;
      });
    }
    return this.checking;
  }
  private async check(revision: number, run: WhatIfRun) {
    while (revision === this.revision) {
      const frontier = this.frontier;
      try {
        const next = await fetchWhatIfRun(this.url, run.run_id);
        if (revision !== this.revision) return;
        if (next.run_id !== run.run_id || next.snapshot_id !== run.snapshot_id || next.plan_id !== run.plan_id ||
            next.mode !== 'what_if' || next.evidence_kind !== 'simulated') throw Error('预演身份与当前会话不符。');
        this.acceptDrift(next);
        if (!this.state.run?.stale_simulation && frontier !== this.frontier) continue;
        this.current = next.stale_simulation === false;
        this.state.error = undefined; this.changed();
      } catch (error) {
        if (revision === this.revision && frontier !== this.frontier) continue;
        this.fail(revision, error);
      }
      return;
    }
  }
  bounds() {
    const run = this.state.run;
    return this.active && run ? { start: 0, at: this.state.offset, end: run.timeline.end_s } : undefined;
  }
  async seek(offset: number, active = () => true) {
    const run = this.state.run, range = this.bounds();
    if (!run || !range || !Number.isInteger(offset) || offset < 0 || offset > range.end) return;
    const revision = this.revision, frameId = ++this.frameRevision;
    try {
      const frame: WhatIfFrame = await fetchWhatIfFrame(this.url, run.run_id, offset);
      if (revision !== this.revision || frameId !== this.frameRevision || !active()) return;
      if (frame.offset_s !== offset || frame.run_id !== run.run_id || frame.snapshot_id !== run.snapshot_id ||
          [frame, frame.baseline, frame.candidate].some((f) => f?.mode !== 'what_if' || f.evidence_kind !== 'simulated')) {
        throw Error('预演帧的时间、会话或证据类型不一致。');
      }
      this.acceptDrift(frame);
      this.state.frame = frame; this.state.offset = offset; this.changed();
    } catch (error) {
      if (frameId === this.frameRevision && active()) this.fail(revision, error);
    }
  }
}

export function createSimulation(url: string, changed: () => void, pause: () => void, context: WhatIfContext) {
  return new SimulationController(url, changed, pause, context);
}
