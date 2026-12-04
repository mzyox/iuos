import './test_cockpit_views.mjs';
import './test_twin_controls.mjs';
import './test_what_if_render.mjs';
import './test_reports.mjs';
import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { cancelChatSession, createSession, deleteSession, fetchAgentConfig, fetchApprovals, fetchCatalog, fetchHealth, fetchSessions, fetchState, saveAgentConfig, sendChatMessage, submitDecision, subscribeEvents } from './src/api.ts';
import { renderApproval, renderApprovalQueue, renderOperations, renderResources, renderSagaProgress } from './src/render_cockpit.ts';
import { updateComposerButtons } from './src/render_chat.ts';
import { payload, escaped, base, now, ticket, progress, diagnostics, plant, config, step, session, safeMarkup } from './ui_test_fixtures.mjs';

test('renders approval details and restricts decision controls to pending tickets with a workstation', () => {
  const html = renderApproval(ticket, true);
  safeMarkup(html, ticket.approval_id, ticket.plan_id, ticket.cert_id, ticket.change_digest,
    '到期时间', 'name="actor"', 'name="decision_note"', '批准并下发', '拒绝此变更');
  assert.doesNotMatch(renderApproval(ticket, false), /decision-form/);
  const rejected = renderApproval({ ...ticket, status: 'rejected', decision_note: payload }, true);
  safeMarkup(rejected, '已拒绝');
  assert.doesNotMatch(rejected, /decision-form/);
  const recovery = renderApproval({ ...ticket, status: 'recovery_required', expires_at_unix: Number.NaN }, true);
  assert.match(recovery, /id="approval-verdict" class="pill bad">需要恢复/);
  assert.ok(!recovery.includes('Invalid Date'));
  safeMarkup(renderApprovalQueue([{ ...ticket, approval_id: payload }], true), `data-ticket="${escaped}"`);
  const past = { ...ticket, expires_at_unix: Math.floor(Date.now() / 1000) - 30 };
  const expired = renderApproval(past, true);
  assert.ok(expired.includes('已过期'));
  assert.doesNotMatch(expired, /decision-form|批准并下发|拒绝此变更/);
  assert.doesNotMatch(renderApprovalQueue([past], true), /data-ticket=/);
  const staleHtml = renderResources({ ...plant, telemetry: [
    { resource_id: 'R0', observed_at: now, state: 'running', measurements: { spindle_temp_c: 45, stale: true } },
  ] }, 78);
  assert.ok(staleHtml.includes('遥测过期') && staleHtml.includes('SCADA 过期'));
});

test('previews scheduled operations and safely collapses verified ST in the approval dialog', () => {
  const rich = { ...ticket, approval_id: payload, makespan_min: 42, structured_text: `PROGRAM\n${payload}`,
    operations: [{ order_id: payload, operation_id: 'Mill', resource_ids: ['M1', 'M2'], starts_at: now,
      ends_at: '2026-11-30T08:14:00Z', start_min: 0, end_min: 14, duration_min: 14 }] };
  const html = renderApproval(rich, true);
  safeMarkup(html, '工单', '工序', '分配机台', '时间窗', '时长', '总工期 42 min', '14 min', 'M1、M2', 'Mill',
    `<td>${escaped}</td>`, `<details class="approval-program" data-detail="st-${escaped}">`,
    `<summary>查看 ST 控制程序</summary><pre><code>PROGRAM\n${escaped}</code></pre>`, 'id="saga-progress" aria-live="polite"');
  assert.doesNotMatch(renderApproval(ticket, true), /<table\b|查看 ST 控制程序/);
});

test('keeps candidates distinct from APS/MES read-backs and displays process drift', () => {
  const row = { order_id: 'order', resource_ids: ['line'], starts_at: now, ends_at: now };
  const state = { ...plant, planning: { opening_buffers: { WP: 0, PA: 0 },
    candidate_plan: { makespan_s: 145, total_cost: 1, schedules: { c: { ...row, operation_id: 'candidate-only' } } } },
    schedules: { a: { ...row, operation_id: 'aps-written' } },
    executions: { e: { ...row, operation_id: 'mes-written', resource_id: 'assembly', unit_id: 'unit-x',
      state: 'scheduled', completed_quantity: 0 } },
    diagnostics: { ...diagnostics, process_version_drift: [{ order_id: 'order', source: 'MES',
      observed_version: 'old-digest', expected_version: 'new-digest' }] } };
  const html = renderOperations(state);
  assert.match(html, /候选排程[\s\S]*candidate-only[\s\S]*诊断告警[\s\S]*old-digest[\s\S]*APS 排程 · 已下发[\s\S]*aps-written[\s\S]*MES 生产执行[\s\S]*mes-written[\s\S]*unit-x/);
  const emptyState = renderOperations({ ...state, schedules: {}, executions: {} });
  assert.match(emptyState, /暂无已下发排程/);
  assert.match(emptyState, /暂无已下发执行/);
});

test('ERPNext owns reporting and the cockpit shows posted actual times safely', () => {
  const row = { order_id: 'order', operation_id: 'cut', resource_id: 'line', unit_id: payload,
    starts_at: now, ends_at: now, completed_quantity: 0 };
  const executions = Object.fromEntries(['scheduled', 'running', 'completed'].map((state) => [
    state, { ...row, execution_id: state + payload, state, actual_starts_at: state === 'scheduled' ? '' : '2027-06-07T11:30:00Z',
      actual_ends_at: state === 'completed' ? '2028-01-02T02:30:00Z' : '', completed_quantity: Number(state === 'completed') },
  ]));
  const html = renderOperations({ ...plant, executions });
  safeMarkup(html, '已排程 1', '执行中 1', '已完工 1', '待开工', 'ERPNext', 'IUOS Dispatch Execution', '2027', '2028');
  assert.doesNotMatch(html, /data-execution=|datetime-local/);
});

test('shows seconds in the approval window for explicit and older exact timestamps', () => {
  const op = { order_id: 'order', operation_id: 'prep', resource_ids: ['line'], starts_at: now,
    ends_at: '2026-11-30T08:02:25Z', duration_min: 3 };
  for (const operation of [op, { ...op, duration_s: 145 }]) {
    assert.match(renderApproval({ ...ticket, operations: [operation] }, true), />145 s</);
  }
  const shifted = renderApproval({ ...ticket, plant_timezone: 'Pacific/Honolulu', operations: [op] }, true);
  assert.ok(shifted.includes(new Date(now).toLocaleString('zh-CN', { timeZone: 'Pacific/Honolulu' })));
  assert.ok(shifted.includes('Pacific/Honolulu'));
  assert.match(renderApproval({ ...ticket, operations: [{ ...op, duration_s: 120,
    ends_at: '2026-11-30T08:02:00Z', duration_min: 2 }] }, true), />2 min</);
});

test('renders live Saga transitions with adapter labels, status tones and escaped step errors', () => {
  const html = renderSagaProgress(progress);
  safeMarkup(html, '下发进度', 'APS 排程', 'MES 执行', 'PLC 控制', `PLC 控制 <code>${escaped}</code>`,
    'pill warn">正在回滚', 'pill good">已提交', 'pill bad">需要恢复', `<p class="feedback">${escaped}</p>`);
  assert.match(renderSagaProgress({ ...progress, status: 'running' }), /pill good">执行中/);
  assert.match(renderSagaProgress({ ...progress, status: 'rolled_back' }), /pill warn">已回滚/);
});

test('toggles send and stop controls and retains keyboard focus through cancellation', (t) => {
  const send = { attributes: {}, setAttribute(name, value) { this.attributes[name] = value; } };
  const stop = { ...send, attributes: {}, focus() { fakeDocument.activeElement = this; } };
  const chat = { focus() { fakeDocument.activeElement = this; } };
  const fakeDocument = { activeElement: send, getElementById: (id) => ({ send, 'stop-chat': stop }[id]) };
  globalThis.document = fakeDocument;
  t.after(() => { delete globalThis.document; });
  updateComposerButtons(chat, true, false, false);
  assert.deepEqual([send.hidden, stop.hidden, fakeDocument.activeElement], [true, false, stop]);
  updateComposerButtons(chat, true, false, true);
  assert.equal(stop.attributes['aria-disabled'], 'true');
  updateComposerButtons(chat, false, false, false);
  assert.deepEqual([send.hidden, stop.hidden, fakeDocument.activeElement], [false, true, chat]);
});

test('uses the token only for allowlisted loopback mutations and refuses redirects', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push({ url: String(url), init, headers: new Headers(init.headers) });
    return init.method === 'DELETE' ? new Response(null, { status: 204 }) : Response.json({});
  });
  const getters = [fetchHealth, fetchState, fetchApprovals, fetchAgentConfig, fetchCatalog, fetchSessions];
  await Promise.all(getters.map((get) => get(base)));
  await fetchCatalog('http://example.org');
  const token = 'private-workstation-test-token';
  const id = 'session /?#';
  const decision = { approved: false, actor: 'operator', decision_note: 'verified' };
  const update = { provider_mode: 'custom', api: 'openai-responses', base_url: 'https://model.example/v1',
    model: 'model-id', api_key: '', clear_api_key: true };
  const writes = [
    (url, credential) => submitDecision(url, ticket.approval_id, credential, decision),
    (url, credential) => saveAgentConfig(url, credential, update),
    (url, credential) => createSession(url, credential, '新建会话'),
    (url, credential) => sendChatMessage(url, credential, id, '工单分析'),
    (url, credential) => cancelChatSession(url, credential, id),
    (url, credential) => deleteSession(url, credential, id),
  ];
  await Promise.all(writes.map((write) => write(base, token)));
  for (const write of writes) {
    await assert.rejects(write(base, ''));
    for (const origin of ['http://example.org', 'http://localhost', 'http://127.1', 'http://[::1]',
      'http://user@127.0.0.1', 'http://127.0.0.1.example.org', 'https://127.0.0.1']) {
      await assert.rejects(write(origin, token));
    }
  }
  await assert.rejects(submitDecision(base, '..', token, decision));
  await assert.rejects(deleteSession(base, token, '.'));
  await assert.rejects(sendChatMessage(base, token, '', '文本'));
  await assert.rejects(cancelChatSession(base, token, '..'));
  assert.equal(requests.length, 13);
  assert.ok(requests.every(({ init }) => init.redirect === 'error' && init.credentials === 'omit'));
  const reads = requests.slice(0, 7);
  assert.ok(reads.every(({ init, headers }) => !init.method && !headers.has('X-IUOS-Approval-Token')));
  assert.deepEqual(reads.map(({ url }) => new URL(url).pathname), [
    '/api/health', '/api/v1/state', '/api/v1/approvals', '/api/v1/agent/config',
    '/api/v1/catalog', '/api/v1/agent/sessions', '/api/v1/catalog',
  ]);
  const mutations = requests.slice(7);
  assert.ok(mutations.every(({ url, headers }) => url.startsWith(base + '/') && headers.get('X-IUOS-Approval-Token') === token));
  const verifyPath = '/api/v1/agent/sessions/session%20%2F%3F%23';
  assert.deepEqual(mutations.map(({ url, init }) => [url.slice(base.length), init.method, init.body && JSON.parse(init.body)]), [
    ['/api/v1/approvals/approval%20%2F%3F%23/decision', 'POST', decision], ['/api/v1/agent/config', 'POST', update],
    ['/api/v1/agent/sessions', 'POST', { title: '新建会话' }], [verifyPath + '/messages', 'POST', { text: '工单分析' }],
    [verifyPath + '/cancel', 'POST', undefined], [verifyPath, 'DELETE', undefined],
  ]);
});

test('SSE forwards staged and resolved tickets, Saga progress and full agent session snapshots', (t) => {
  const messages = [], options = [], connections = [];
  const original = globalThis.EventSource;
  t.after(() => { if (original === undefined) delete globalThis.EventSource; else globalThis.EventSource = original; });
  globalThis.EventSource = class extends EventTarget {
    constructor(...args) { super(); options.push(args); }
  };
  const source = subscribeEvents(base, (message) => messages.push(message), (connected) => connections.push(connected));
  assert.deepEqual(options, [[new URL(`${base}/api/v1/events`), { withCredentials: false }]]);
  source.onopen();
  const agent = { session_id: session.id, session };
  for (const [type, data] of [['approval.staged', ticket], ['saga.progress', progress],
    ['twin.updated', { plant_namespace: 'simulation.test' }],
    ['execution.started', { execution_id: 'exec-id' }], ['execution.completed', { execution_id: 'exec-id' }],
    ['approval.resolved', { ...ticket, status: 'committed' }], ['agent.event', agent]]) {
    source.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(data) }));
  }
  source.dispatchEvent(new MessageEvent('approval.staged', { data: 'invalid' }));
  source.dispatchEvent(new MessageEvent('agent.event', { data: JSON.stringify({ ...agent, session_id: 'mismatch' }) }));
  for (const invalid of [null, { ...progress, tx_id: 7 }, { ...progress, status: 'unknown' },
    { ...progress, steps: [null] }, { ...progress, steps: [{ ...progress.steps[0], error: {} }] }]) {
    source.dispatchEvent(new MessageEvent('saga.progress', { data: JSON.stringify(invalid) }));
  }
  source.onerror();
  assert.deepEqual(connections, [true, false]);
  assert.deepEqual(messages, [
    { type: 'approval.staged', ticket }, { type: 'saga.progress', ...progress },
    { type: 'twin.updated' },
    { type: 'execution.started', execution_id: 'exec-id' }, { type: 'execution.completed', execution_id: 'exec-id' },
    { type: 'approval.resolved', ticket: { ...ticket, status: 'committed' } },
    { type: 'agent.event', ...agent },
  ]);
});

test('shows escaped assumptions and every late order before approval', () => {
  const html = renderApproval({ ...ticket, allow_tardiness: true, total_tardiness_s: 55,
    tardiness_s: { A: 15, B: 25, C: 0 }, ad_hoc_unavailable_windows: [
      { resource_id: 'R9', starts_at: now, ends_at: '2026-11-30T08:10:03Z', reason: payload }] }, true);
  safeMarkup(html, 'role="alert"', '临时停机假设 · R9', '08:10:03Z', '逾期订单 A · 15 秒', '逾期订单 B · 25 秒', '加权总拖期 55 秒');
  assert.doesNotMatch(html, /逾期订单 C/);
});

const historyAt = '2026-11-30T08:00:01Z';
const gap = { stream_id: payload, from_sequence_no: 6, to_sequence_no: 8, start_at: now, end_at: historyAt, snapshot_id: 'recover-9' };
const twinTimeline = { start_at: now, end_at: historyAt, anchors: [{ at: historyAt, summary: payload, kind: 'alarm' }],
  keyframes: [{ at: now, snapshot_id: 'opening' }], data_gaps: [gap] };
const twinState = {
  plant_namespace: 'simulation.test', resources: [
    { resource_id: payload, state: 'idle', layout: { zone: 'Cut', stage_order: 0, lane_index: 0, downstream_ids: ['Rack'] } },
    { resource_id: 'Press', layout: { zone: 'Form', stage_order: 1, lane_index: 0, upstream_ids: ['Rack'] } }],
  telemetry: [{ resource_id: payload, telemetry_stale: true, state: 'running', metrics: { spindle_temp_c: 41 } }],
  units: [{ unit_id: 'Unit B', evidence_kind: 'confirmed', position_revision: 9, current_position: { kind: 'station', ref_id: payload } },
    { unit_id: 'Unit A', evidence_kind: 'logical_projection', position_revision: 0, current_position: { kind: 'buffer', ref_id: 'Rack' } }],
  buffers: [{ buffer_id: 'Rack', kind: 'multi_lane', upstream_ids: [payload], downstream_ids: ['Press'], capacity: 8, min_lag_s: 45,
    occupants: ['Last', 'Unit A', 'AwaitingSlot'], lanes: [
    { lane_id: 'Lane B', capacity: 4, units: [] }, { lane_id: 'Lane A', capacity: 4, units: [
      { position_index: 3, unit_id: 'Last' }, { position_index: 0, unit_id: 'Unit A' }] }] }],
  assemblies: [{ parent_unit_id: 'Unit A', operation_id: 'Fit', kitting_ready: false, slots: [{ slot_id: 'Motor', quantity: 1, bound_unit_ids: [] }] }],
};

test('twin topology joins station and lane facts, deduplicates arrows and escapes adapter data', async () => {
  const { renderTwin } = await import('./src/render_twin.ts');
  const html = renderTwin({ mode: 'live', frame: { mode: 'live', at: now, state: twinState, active_gaps: [] } });
  for (const part of [`data-from="${escaped}" data-to="Rack"`, 'data-from="Rack" data-to="Press"', 'marker-end=',
    '遥测过期', '41 °C', '缺少遥测', '已确认实绩', 'confirmed', '逻辑推演', 'logical_projection', '45 s', 'Lane A', 'Lane B', '尚未齐套', 'Motor']) {
    assert.ok(html.includes(part), part);
  }
  assert.equal((html.match(/data-from=/g) ?? []).length, 2);
  assert.doesNotMatch(html, /<img\b|<script\b/i);
  assert.match(html, /Lane A[\s\S]*#0[\s\S]*Unit A[\s\S]*#3[\s\S]*Last/);
  assert.match(html, /#0[\s\S]*Unit A[\s\S]*logical_projection[\s\S]*#3/);
  assert.match(html, /槽位未确认[\s\S]*AwaitingSlot/);
  const ahead = { ...twinState.telemetry[0], clock_anomaly: true, observed_at: '2026-11-30T08:01:10Z' };
  const anomaly = renderTwin({ mode: 'live', frame: { mode: 'live', at: now,
    state: { ...twinState, telemetry: [ahead] }, active_gaps: [] } });
  assert.match(anomaly, /采样时钟超前/);
  assert.ok(anomaly.includes(ahead.observed_at));
});

test('historical frame carries the lock, integer-second seeks, anchors, gap range and recovery provenance', async () => {
  const { renderTwin } = await import('./src/render_twin.ts');
  const html = renderTwin({ mode: 'replay', timeline: twinTimeline, at: historyAt,
    frame: { mode: 'replay', at: historyAt, state: twinState, state_sha256: 'canonical-digest', active_gaps: [gap] } });
  for (const part of ['历史只读回放 · 禁止现场写入', 'type="range"', 'step="1"', 'data-twin-seek=', '数据缺口', '6–8',
    'canonical-digest', 'recover-9', '关键帧', '排程预演', escaped]) assert.ok(html.includes(part), part);
  assert.doesNotMatch(html, /<form|data-action="(?:queue|new)"|<img\b/);
});

test('switching modes and seeking out of order never displays a late Live or historical response', async (t) => {
  const { createTwinController } = await import('./src/twin_controller.ts');
  const pendingReads = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.ok(!init.method && !new Headers(init.headers).has('X-IUOS-Approval-Token'));
    return new Promise((resolve) => pendingReads.push({ url, respond: (data) => resolve(Response.json(data)) }));
  });
  const controller = createTwinController(base, () => {});
  const live = controller.select('live');
  const history = controller.select('replay');
  assert.deepEqual(pendingReads.map(({ url }) => url.pathname), ['/api/v1/twin/live', '/api/v1/twin/timeline']);
  pendingReads[0].respond({ mode: 'live', at: now, state: twinState });
  await live;
  assert.equal(controller.model.frame, undefined);
  pendingReads[1].respond(twinTimeline);
  await new Promise((resolve) => setImmediate(resolve));
  const older = controller.seek(now);
  assert.deepEqual(pendingReads.slice(2).map(({url}) => Date.parse(url.searchParams.get('at'))), [Date.parse(historyAt), Date.parse(now)]);
  pendingReads[3].respond({ mode: 'replay', at: now, state: twinState });
  await older;
  pendingReads[2].respond({ mode: 'replay', at: historyAt, state: twinState });
  await history;
  assert.equal(controller.model.frame.at, now);
  await controller.refreshLive();
  assert.equal(pendingReads.length, 4);
  controller.leave();
});

test('twin view explains how to enable the gateway when running an existing native profile', async (t) => {
  const { createTwinController } = await import('./src/twin_controller.ts');
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ error: 'Configure southbound.adapter_url to enable the twin' }, { status: 503 }));
  const twin = createTwinController(base, () => {});
  await twin.select('live');
  assert.match(twin.model.error, /southbound\.adapter_url/);
  assert.equal(twin.model.frame, undefined);
});
