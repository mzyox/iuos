import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { renderWhatIf } from './src/render_what_if.ts';

const untrusted = '"><img src=x onerror="alert(1)">';
const summary = { run_id: 'forecast', mode: 'what_if', evidence_kind: 'simulated', plan_id: 'plan',
  snapshot_id: 'cut', plant_namespace: 'plant', status: 'READY', stale_simulation: false, stale_reasons: [],
  created_at: '2026-12-03T08:00:00Z', title: untrusted };
const metrics = { makespan_s: 600, throughput_units: 2, tardiness_s: 12, utilization: .5,
  blocking_time_s: 5, starvation_time_s: 2, setup_time_s: 7, buffer_peak: { peak_occupancy: 2, peak_utilization: .5 },
  material_shortage: { shortage_wait_s: 3, unmet_count: 1 }, wip: { average_units: 1.25, peak_units: 3 } };
const directions = { makespan_s: 'indeterminate', throughput_units: 'improved', tardiness_s: 'worsened',
  utilization: 'unchanged', buffer_peak: { peak_occupancy: 'unchanged', peak_utilization: 'improved' },
  material_shortage: { shortage_wait_s: 'improved', unmet_count: 'worsened' },
  wip: { average_units: 'improved', peak_units: 'unchanged' } };
const causes = { blocking_by_buffer: { queue: 60 }, starvation_by_reason: { material_wait: 60 },
  unmet_materials: [{ item_id: untrusted, shortage_quantity: 4, stock_uom: 'kg', unit_id: 'unit1' }],
  tardy_orders: [{ order_id: 'order-1', tardiness_s: 30, weighted_tardiness_s: 90 }],
  sequence_violations: [{ rule: 'sliding_window_caps', unit_ids: ['unit1', 'unit2'] }] };
const run = { ...summary, metrics: { baseline: metrics, candidate: { ...metrics, throughput_units: 3 },
  delta: { ...metrics, throughput_units: 1 } }, improvement_direction: directions,
  bottlenecks: { baseline: causes, candidate: causes }, timeline: { end_s: 720,
    anchors: { baseline: [{ offset_s: 12, kind: 'buffer_enter' }], candidate: [{ offset_s: 42, kind: 'buffer_exit' }] } } };
const position = { kind: 'buffer', ref_id: 'queue', lane_id: 'east', position_index: 0, evidence_kind: 'simulated' };
const track = { mode: 'what_if', evidence_kind: 'simulated', stations: ['running', 'idle', 'setup', 'blocked', 'starved', 'down']
  .map((state, i) => ({ resource_id: i ? state : 'first', capacity: 1, state, evidence_kind: 'simulated', occupants: [],
    layout: i ? {} : { stage_order: 1, downstream_ids: ['idle'] } })), units: [
  { unit_id: 'unit1', current_position: position, evidence_kind: 'simulated' }], buffers: [
  { buffer_id: 'queue', kind: 'fifo_lane', capacity: 2, min_lag_s: 0, upstream_ids: ['first'], downstream_ids: ['idle'],
    evidence_kind: 'simulated', occupants: ['unit1'], lanes: [{ lane_id: 'east', capacity: 2,
      units: [{ unit_id: 'unit1', position_index: 0 }] }] }] };
const frame = { ...summary, offset_s: 42, baseline: track, candidate: { ...track, stations: [
  { resource_id: 'candidate-only', state: 'starved', capacity: 1, evidence_kind: 'simulated', occupants: [] }] } };
const screen = { runs: [summary], run, frame, plans: [{ plan_id: 'plan', snapshot_id: 'cut', label: untrusted }],
  offset: 42, playing: false, speed: 10, handoffReason: '' };

test('shows both plans, nested metric values, per-component directions, and root causes', () => {
  const html = renderWhatIf(screen);
  for (const label of ['Makespan', 'Throughput', 'Tardiness', 'Utilization', 'Blocking Time', 'Starvation Time',
    'Setup Time', 'Buffer Peak', 'Material Shortage', 'WIP', 'Delta']) assert.ok(html.includes(label), label);
  for (const key of Object.keys(metrics)) assert.equal(html.split(`data-metric="${key}"`).length, 2, key);
  for (const badge of ['indeterminate', 'improved', 'worsened', 'unchanged']) assert.ok(html.includes(badge));
  for (const part of ['1.25', '50%', 'order-1', '90', 'sliding_window_caps', 'material_wait', 'kg']) assert.ok(html.includes(part), part);
  assert.match(html, /&lt;img/);
  assert.doesNotMatch(html, /<img\b/);
});

test('synchronized controls bind to the selected run frame and expose simulated unit positions and frozen edges', () => {
  const html = renderWhatIf(screen);
  assert.match(html, /id="what-if-offset"[^>]*max="720"[^>]*value="42"/);
  for (const rate of [1, 10, 60]) assert.ok(html.includes(`data-what-if-speed="${rate}"`));
  for (const offset of [12, 42]) assert.ok(html.includes(`data-what-if-offset="${offset}"`));
  for (const state of ['running', 'idle', 'setup', 'blocked', 'starved', 'down']) assert.ok(html.includes(`>${state}<`));
  for (const value of ['data-from="first" data-to="idle"', 'candidate-only', 'east', '#0', 'unit1', '模拟推演 · simulated']) {
    assert.ok(html.includes(value), value);
  }
  assert.doesNotMatch(html, /confirmed/);
  assert.doesNotMatch(renderWhatIf({ ...screen, frame: { ...frame, evidence_kind: 'confirmed' } }), /candidate-only/);
  assert.doesNotMatch(renderWhatIf({ ...screen, frame: { ...frame, run_id: 'other' } }), /candidate-only/);
  assert.doesNotMatch(renderWhatIf({ ...screen, frame: { ...frame, offset_s: 40 } }), /candidate-only/);
});

test('stale evidence or missing approval blocks the handoff with an explanatory message', () => {
  const button = html => html.match(/<button\b[^>]*data-what-if-approval[^>]*>/)?.[0];
  assert.doesNotMatch(button(renderWhatIf(screen)), /disabled/);
  const stale = { ...run, status: 'STALE_SIMULATION', stale_simulation: true, stale_reasons: ['revisions.mes', untrusted] };
  const html = renderWhatIf({ ...screen, run: stale });
  assert.match(html, /role="alert"[\s\S]*STALE_SIMULATION[\s\S]*revisions\.mes/);
  assert.match(button(html), /disabled/);
  assert.doesNotMatch(html, /<img\b/);
  const mismatched = renderWhatIf({ ...screen, handoffReason: '没有匹配的待审批单' });
  assert.match(button(mismatched), /disabled/);
  assert.match(mismatched, /没有匹配的待审批单/);
});

test('lists retained forecasts and offers all three optional assumptions with escaped drafts', () => {
  const html = renderWhatIf({ ...screen, draft: { horizon_s: '500', material_delays: '</textarea>' + untrusted } });
  for (const name of ['plan_id', 'ad_hoc_unavailable_windows', 'material_delays', 'horizon_s']) {
    assert.ok(html.includes(`name="${name}"`), name);
  }
  assert.match(html, /id="what-if-run"[\s\S]*value="forecast"/);
  assert.match(html, /value="500"/);
  assert.match(html, /&lt;\/textarea&gt;/);
  assert.doesNotMatch(html, /<img\b/);
});
