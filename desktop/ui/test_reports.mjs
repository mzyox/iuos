import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { renderReports } from './src/render_reports.ts';
import { renderApproval, approvalStatus, renderSagaProgress } from './src/render_cockpit.ts';
import { fetchReports } from './src/api.ts';
import { createWorkstationApprovals } from './src/workstation_approvals.ts';
import { payload, escaped, base, ticket, plant, safeMarkup } from './ui_test_fixtures.mjs';

const first = { ...ticket, cert_id: 'prerequisite-1', record_reconciliation: { owner: payload,
  actions: [{ target: 'inventory_reservation', payload: { lot_id: payload, quantity: 2 } },
    { target: 'assembly_binding', payload: { new_child_unit_id: payload, slot_id: 'slot' } }] } };
const second = { ...ticket, record_reconciliation: { prerequisite: 'approval-a' } };
const batch = { batch_id: payload, member_instance_ids: [payload], member_count: 1, release_s: 20 };
const reportRow = { kind: 'planning', status: 'UNKNOWN', report_id: payload, snapshot_id: payload, stale: true };

test('read-only planning, batches, scenarios, empty and stale reports remain distinct', () => {
  assert.match(renderReports(plant), /暂无报告/);
  const state = { ...plant, recent_approvals: [{ ...first, status: 'committed' }, second],
    reports: { total: 9, offset: 0, next_offset: 8, items: [
      reportRow, { ...reportRow, status: 'INFEASIBLE', proof_level: 'sufficient' },
      { ...reportRow, status: 'FEASIBLE', feasible: true, makespan_s: 20, production_batches: [batch], material_claim_count: 3 },
      { ...reportRow, kind: 'prescription', status: 'PROVEN_MINIMUM', top_k_proven: false,
        prescriptions: [{ actions: [{ kind: payload, object_id: payload, delta_s: 7 }] }] },
      { ...reportRow, kind: 'robustness', status: 'BUDGET_EXHAUSTED', completed_pairs: 1, requested_pairs: 6 },
    ] } };
  const html = renderReports(state);
  safeMarkup(html, '已陈旧', '未判定', '已证无解', '批生产', '物料认领', '前置动作已回读', '待二次批准',
    '处方', '鲁棒性', '1 / 6', '下一页');
  assert.doesNotMatch(html, /decision-form|批准并下发|已派工/);
});

test('approval phase and target readback are explicit even with partial success', () => {
  safeMarkup(renderApproval(first, true), '批准前置动作', '库存预留', '合装绑定', escaped);
  safeMarkup(renderApproval(second, true), '二次批准', 'approval-a');
  assert.doesNotMatch(renderApproval(first, false), /decision-form/);
  assert.match(approvalStatus({ ...first, status: 'committed' }), /前置动作已回读/);
  const receipt = (adapter) => ({ adapter, after_versions: { R: 'rev' } });
  const submitted = { ...second, status: 'committed', receipts: [receipt('schedule')] };
  assert.match(approvalStatus(submitted), /回读不全/);
  assert.match(approvalStatus({ ...submitted, receipts: [...submitted.receipts, receipt('execution')] }), /已提交且回读/);
  safeMarkup(renderSagaProgress({ status: 'recovery_required', steps: [
    { adapter: 'inventory_reservation', status: 'committed' },
    { adapter: 'assembly_binding', status: 'recovery_required', error: payload }] }), '库存预留', '合装绑定', '需要恢复');
});

test('paging reads only explicitly requested plant reports without a workstation token', async t => {
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(url.pathname, '/api/v1/state');
    assert.equal(url.searchParams.get('order_id'), payload);
    assert.equal(url.searchParams.get('reports'), '1');
    assert.equal(init.method ?? 'GET', 'GET');
    assert.equal(init.headers, undefined);
    return Response.json({ reports: { total: 0 } });
  });
  assert.deepEqual(await fetchReports(base, { order_id: payload }), { total: 0 });
});

test('no credential, cancellation, expiry and duplicate clicks cannot submit a second decision', async t => {
  const old = [globalThis.document, globalThis.window, globalThis.FormData];
  t.after(() => { [globalThis.document, globalThis.window, globalThis.FormData] = old; });
  const feedback = {};
  globalThis.document = { getElementById: () => ({ ...feedback, classList: { toggle() {} }, querySelectorAll: () => [] }) };
  globalThis.window = { setTimeout: () => 1 };
  globalThis.FormData = class { get(k) { return { actor: 'person', decision: 'reject' }[k]; } };
  let writes = 0;
  t.mock.method(globalThis, 'fetch', async () => { writes++; return Response.json({ ...first, status: 'rejected' }); });
  const options = { kernelUrl: base, token: '', dialog: { open: true }, allowed: () => true, confirm: async () => true,
    changed() {}, committed() {} };
  const ws = createWorkstationApprovals(options);
  ws.ticket = first;
  await ws.decide({}, {});
  options.token = 'station';
  options.confirm = async () => false;
  await ws.decide({}, {});
  options.confirm = async () => true;
  ws.ticket = { ...first, expires_at_unix: 1 };
  await ws.decide({}, {});
  assert.equal(writes, 0);
  ws.ticket = first;
  await Promise.all([ws.decide({}, {}), ws.decide({}, {})]);
  assert.equal(writes, 1);
  assert.equal(ws.ticket.status, 'rejected');
});

test('discrete coverage lists the qualified scope with escaped text', () => {
  const coverage = { sequence_setup: { maturity: 'L4', admission_scope: '单机换型 ' + payload } };
  const html = renderReports({ ...plant, reports: { total: 1, items: [{ ...reportRow, coverage }] } });
  safeMarkup(html, '适用范围', '单机换型', escaped);
});
