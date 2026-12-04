import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createTwinController } from './src/twin_controller.ts';
import { bindTwinControls } from './src/twin_controls.ts';

const url = 'http://127.0.0.1:8000';
const ticket = { approval_id: 'A-2', plan_id: 'P', snapshot_id: 'S', status: 'pending', expires_at_unix: 4e9 };
const summary = { run_id: 'R', plan_id: 'P', snapshot_id: 'S', mode: 'what_if', evidence_kind: 'simulated',
  status: 'READY', stale_simulation: false, stale_reasons: [] };
const report = { ...summary, timeline: { end_s: 25 } };
const track = { mode: 'what_if', evidence_kind: 'simulated', buffers: [], units: [], stations: [] };
function frame(offset) {
  return { ...summary, offset_s: offset, baseline: track, candidate: track };
}
function harness(t, handler, pending = [{ ...ticket, approval_id: 'wrong', snapshot_id: 'other' }, ticket]) {
  const calls = [], opened = [];
  const options = { tickets: () => pending,
    candidate: () => ({ plan_id: 'latest', snapshot_id: 'cut' }), open: (item) => opened.push(item) };
  const twin = createTwinController(url, () => {}, options);
  t.after(() => twin.leave());
  t.mock.method(globalThis, 'fetch', async (endpoint, init) => {
    const path = endpoint.pathname.replace('/api/v1/twin/', '');
    calls.push({ path, init });
    assert.equal(new Headers(init.headers).has('X-IUOS-Approval-Token'), false);
    const result = await handler(path, init, endpoint.searchParams);
    return Response.json(result);
  });
  return { twin, calls, opened };
}
function getRun(path, init, params) {
  if (path === 'what-if/runs') return init.method === 'POST' ? report : [summary];
  if (path === 'what-if/runs/R') return report;
  if (path === 'what-if/runs/R/frame') return frame(Number(params.get('offset_s')));
  throw Error(path);
}
function playbackTimers(t) {
  let now = 0, callback, delay;
  t.mock.method(performance, 'now', () => now);
  t.mock.method(globalThis, 'setTimeout', (cb, ms) => { callback = cb; delay = ms; return 9; });
  t.mock.method(globalThis, 'clearTimeout', () => {});
  return {
    tick: () => { now += delay; return callback(); },
    advance: (ms) => { now += ms; }, get delay() { return delay; },
  };
}
test('create a simulation from its frozen plan with optional disturbances and hand off only the exact ticket', async (t) => {
  const { twin, opened, calls } = harness(t, getRun);
  await twin.select('what_if');
  assert.equal(twin.model.whatIf.run.run_id, 'R');
  assert.deepEqual(twin.model.whatIf.plans.map((item) => [item.label, item.plan_id]),
    [['待签批', 'P'], ['最新候选', 'latest']]);
  await twin.simulation.approve();
  assert.deepEqual(opened, [ticket]);
  twin.simulation.draft({ plan_id: 'P', material_delays: '{"material":4}', horizon_s: '25',
    ad_hoc_unavailable_windows: '[{"resource_id":"M","start_s":5,"end_s":10}]' });
  await twin.simulation.create();
  const post = calls.find(({ init }) => init.method === 'POST');
  assert.equal(new Headers(post.init.headers).get('Content-Type'), 'application/json');
  assert.deepEqual(JSON.parse(post.init.body), { plan_id: 'P', snapshot_id: 'S',
    assumptions: { material_delays: { material: 4 }, horizon_s: 25,
      ad_hoc_unavailable_windows: [{ resource_id: 'M', start_s: 5, end_s: 10 }] } });
  twin.simulation.draft({ plan_id: 'P', material_delays: '{broken' });
  await twin.simulation.create();
  assert.match(twin.model.whatIf.error, /JSON/);
  assert.equal(calls.filter(({ init }) => init.method === 'POST').length, 1);
});
test('an event immediately fences the handoff; a late frame cannot clear drift or resurrect a departed mode', async (t) => {
  let stale = false, release;
  const { twin, opened } = harness(t, (path, init, params) => {
    if (path.endsWith('/frame') && params.get('offset_s') === '2') return new Promise((resolve) => { release = resolve; });
    if (path.endsWith('/R') && stale) return { ...report, status: 'STALE_SIMULATION',
      stale_simulation: true, stale_reasons: ['watermark'] };
    return getRun(path, init, params);
  });
  await twin.select('what_if');
  const delayed = twin.simulation.seek(2);
  stale = true;
  const updating = twin.simulation.refreshStatus();
  assert.ok(twin.model.whatIf.handoffReason);
  await twin.simulation.approve();
  await updating;
  release(frame(2));
  await delayed;
  assert.deepEqual(twin.model.whatIf.run.stale_reasons, ['watermark']);
  await twin.simulation.approve();
  assert.deepEqual(opened, []);
  const abandoned = twin.simulation.seek(2);
  twin.leave();
  release(frame(2));
  await abandoned;
  await twin.simulation.approve();
  assert.deepEqual(opened, []);
});
test('Replay and What-If use bounded second steps and stop requesting frames on exit', async (t) => {
  const start = '2026-01-01T00:00:00Z', end = '2026-01-01T00:00:08Z';
  const { tick } = playbackTimers(t);
  const { twin, calls } = harness(t, (path, init, params) => {
    if (path === 'timeline') return { start_at: start, end_at: end };
    if (path === 'replay') return { mode: 'replay', at: params.get('at'), state: {} };
    return getRun(path, init, params);
  });
  await twin.select('replay');
  assert.equal(twin.locked, true);
  twin.speed(5);
  await twin.play();
  assert.equal(twin.model.at, start);
  await tick();
  assert.equal(twin.model.at, '2026-01-01T00:00:05Z');
  await tick();
  assert.equal(twin.model.at, end);
  assert.equal(twin.model.playing, false);
  await twin.select('what_if');
  assert.equal(twin.locked, false);
  twin.speed(10);
  await twin.play();
  await tick();
  assert.equal(twin.model.whatIf.frame.offset_s, 10);
  await twin.play();
  const count = calls.length;
  await tick();
  assert.equal(calls.length, count);
  await twin.play();
  twin.leave();
  await tick();
  assert.equal(calls.length, count);
});

test('slow frame reads catch up to elapsed time at the selected speed and cannot move a paused scrubber', async (t) => {
  const timers = playbackTimers(t), offsets = [];
  let release;
  const { twin } = harness(t, (path, init, params) => {
    if (path.endsWith('/R')) return { ...report, timeline: { end_s: 300 } };
    const offset = Number(params.get('offset_s'));
    if (path.endsWith('/frame') && offset > 0) {
      assert.equal(release, undefined, 'only one automatic frame request can be outstanding');
      offsets.push(offset);
      return new Promise((resolve) => { release = () => { release = undefined; resolve(frame(offset)); }; });
    }
    return getRun(path, init, params);
  });
  await twin.select('what_if');
  twin.speed(60); await twin.play();
  const first = timers.tick(); // 1s elapsed
  assert.deepEqual(offsets, [60]);
  timers.advance(1500); release(); await first;
  assert.equal(timers.delay, 0, 'the response arrived after the next scheduled tick');
  const second = timers.tick(); // 2.5s elapsed
  assert.deepEqual(offsets, [60, 150]);
  timers.advance(500); twin.speed(10); // change at 180 simulated seconds
  timers.advance(500); release(); await second;
  const third = timers.tick();
  assert.deepEqual(offsets, [60, 150, 185]);
  await twin.play(); // pause while 185s is loading
  release(); await third;
  assert.equal(twin.model.whatIf.frame.offset_s, 150);
  assert.equal(twin.model.whatIf.playing, false);
});

test('a stale result is published on the first drift response during sustained SSE traffic', async (t) => {
  let hold = false;
  const checks = [];
  const { twin } = harness(t, (path, init, params) => {
    if (hold && path.endsWith('/R')) return new Promise((resolve) => checks.push(resolve));
    return getRun(path, init, params);
  });
  await twin.select('what_if');
  hold = true;
  const checked = twin.simulation.refreshStatus();
  twin.simulation.refreshStatus();
  checks[0]({ ...report, stale_simulation: true, status: 'STALE_SIMULATION', stale_reasons: ['revision'] });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(twin.model.whatIf.run.stale_simulation, true);
  await checked;
});

test('delegated timeline controls seek the same offset and the approval click checks the pending queue again', async (t) => {
  const pending = [ticket], { twin, opened, calls } = harness(t, getRun, pending);
  const handlers = new Map(), output = { textContent: '' };
  bindTwinControls({ addEventListener: (event, handle) => handlers.set(event, handle), querySelector: () => output }, twin);
  const click = (dataset) => handlers.get('click')({ target: { closest: () => ({ dataset, disabled: false }) } });
  const flush = () => new Promise((resolve) => setImmediate(resolve));
  click({ twinMode: 'what_if' });
  await flush();
  const slider = { target: { id: 'what-if-offset', value: '12', valueAsNumber: 12 } };
  handlers.get('input')(slider);
  assert.equal(output.textContent, '12 s');
  handlers.get('change')(slider);
  await flush();
  assert.equal(twin.model.whatIf.frame.offset_s, 12);
  click({ whatIfSpeed: '60' });
  click({ whatIfOffset: '0' });
  await flush();
  assert.equal(twin.model.whatIf.frame.offset_s, 0);
  assert.equal(twin.model.whatIf.speed, 60);
  pending[0] = { ...ticket, snapshot_id: 'other' };
  click({ whatIfApproval: '' });
  await flush();
  assert.ok(twin.model.whatIf.handoffReason.includes('快照'));
  assert.deepEqual(opened, []);
  pending[0] = { ...ticket, expires_at_unix: 1 };
  click({ whatIfApproval: '' });
  await flush();
  assert.deepEqual(opened, []);
  pending[0] = ticket;
  click({ whatIfApproval: '' });
  await flush();
  assert.deepEqual(opened, [ticket]);
  assert.ok(calls.every(({ init }) => !init.method));
});

test('late reports cannot replace the selected run or reopen the approval link on another mode', async (t) => {
  let finish;
  const { twin } = harness(t, (path, init, params) => {
    if (path === 'what-if/runs/old') return new Promise((resolve) => { finish = resolve; });
    if (path === 'live') return { mode: 'live', state: {} };
    return getRun(path, init, params);
  });
  await twin.select('what_if');
  const changing = twin.simulation.select('old');
  await twin.simulation.select('R');
  finish({ ...report, run_id: 'old' });
  await changing;
  assert.equal(twin.model.whatIf.run.run_id, 'R');
  const departed = twin.simulation.select('old');
  await twin.select('live');
  finish({ ...report, run_id: 'old' });
  await departed;
  assert.equal(twin.model.whatIf, undefined);
  assert.equal(twin.model.frame.mode, 'live');
});
