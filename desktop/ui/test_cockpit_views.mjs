import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { icons } from './src/icons.ts';
import { escapeHtml, renderMarkdown } from './src/markdown.ts';
import { renderAdaptersView, renderAudit, renderHealth, renderOperations, renderResources, renderSkillsView } from './src/render_cockpit.ts';
import { renderCommandPalette, renderModelModal, renderModelStatus, renderReasoning, renderSidebar, renderWorkbench } from './src/render_chat.ts';
import { payload, escaped, now, diagnostics, plant, config, step, assistant, session, safeMarkup } from './ui_test_fixtures.mjs';

test('keeps the chat welcome generic while showing the planning shift in the inspector', () => {
  assert.match(renderSidebar(null, null, [], undefined, 'twin'), /data-action="twin" aria-current="page"[\s\S]*产线数字孪生/);
  const shift = { ...plant, planning: {
    date: '2026-12-02', shift_start: '08:00:00', unit_count: 18,
    opening_buffers: { Q1: 2, Q2: 3 }, lines: { R1: { stage: 'inspection', cycle_s: 120, capacity: 9 } },
  } };
  const home = renderWorkbench(undefined, null, null, shift);
  assert.match(home, /IUOS 协同工作台/);
  assert.doesNotMatch(home, /汽车混流排产|18 辆车/);
  assert.match(renderResources(shift, 78), /产线与设备资源[\s\S]*R1[\s\S]*inspection/);
  assert.match(renderOperations({ ...shift, planning: { ...shift.planning, candidate_plan: { makespan_s: 61, total_cost: 0 } } }), /待独立校验/);
  assert.match(renderOperations(shift), /生产订单[\s\S]*期初在制缓冲 · Q1 2 件 · Q2 3 件[\s\S]*候选排程/);
  assert.doesNotMatch(renderOperations(shift) + renderResources(shift, 78), /汽车班次产线|汽车订单|车辆|白车身|焊装/);
  assert.doesNotMatch(renderOperations(shift), /物料到货批次|缺件诊断/);
  const status = { ok: true, ring0_chain_valid: true, adapters: { order: { ready: true }, schedule: { ready: true } } };
  assert.match(renderHealth(status), /2\/2 在线/);
  assert.match(renderSidebar(null, status, [], undefined, 'workbench'), /badge good">2\/2/);
});

test('shows material receipts and explains planning shortages even without a candidate plan', () => {
  const receipt = { id: ' MAT-ASN-01 ', item: ' PACK-STD ', quantity: 3,
    available_at: ' 08:51:00.125 ', available_s: 3061, source_doc: ` ${payload} ` };
  const shortage = { item: 'PACK-STD', shortage_qty: 1, orders: ['SO-01', ` ${payload} `],
    latest_consume_s: 2850, next_supply: receipt };
  const planning = { shift_start: '08:00:00', opening_buffers: { WP: 2, PA: 2 }, candidate_plan: null,
    materials: { supplies: [receipt] }, material_shortages: [shortage] };
  const html = renderOperations({ ...plant, planning });
  safeMarkup(html, '物料到货批次', '缺件诊断', '暂无候选排程。',
    `批次</th><th scope="col">物料</th>`,
    `<td>MAT-ASN-01</td><td>PACK-STD</td><td>3</td><td>08:51:00.125</td><td>${escaped}</td>`,
    `PACK-STD · 缺口 1 · 影响订单 SO-01、${escaped} · 最迟消耗 08:47:30`,
    `下一批 MAT-ASN-01 · 可用时间 08:51:00.125 · 数量 3 · 来源单据 ${escaped}`);
});

test('shows shortages without a future receipt and keeps the candidate plan when there are no shortages', () => {
  const planning = { shift_start: '23:50', opening_buffers: { WP: 1, PA: 3 }, candidate_plan: null,
    material_shortages: [{ item: 'PACK-STD', shortage_qty: 2, orders: ['SO-01'], latest_consume_s: 900, next_supply: null }] };
  const html = renderOperations({ ...plant, planning });
  assert.match(html, /最迟消耗 次日 00:05:00/);
  assert.doesNotMatch(html, /下一批/);
  const feasible = renderOperations({ ...plant, planning: { ...planning,
    material_shortages: [], candidate_plan: { verified: true, makespan_s: 2985, total_cost: 5 } } });
  assert.match(feasible, /未发现物料短缺。/);
  assert.match(feasible, /完工耗时 2985 秒 · 换型代价 5 点 · 已校验/);
});

test('converts elapsed consumption seconds in the shift timezone across daylight saving', () => {
  const planning = { date: '2026-03-08', shift_start: '01:30:00', shift_started_at: '2026-03-08T01:30:00-05:00',
    timezone: 'America/New_York', opening_buffers: { WP: 0, PA: 0 }, candidate_plan: null,
    material_shortages: [{ item: 'PACK-STD', shortage_qty: 1, orders: ['SO-01'], latest_consume_s: 3600,
      next_supply: null }] };
  assert.match(renderOperations({ ...plant, planning }), /最迟消耗 03:30:00/);
});

test('escapes markup and renders Markdown blocks and inline formatting', () => {
  const code = '`';
  const fence = code.repeat(3);
  assert.equal(escapeHtml(payload), escaped);
  assert.equal(escapeHtml(null), '');
  const source = [
    '# 标题', '', `正文 **粗体** *斜体* ${code}${payload}${code}`, '', '- 条目', '- 下一项',
    '1. 首项', '2. 次项', '', '| 项 | 值 |', '| --- | :---: |', `| 状态 | ${payload} |`,
    '', fence + 'ts', payload, fence, '', `[危险](javascript:alert(1)) ${payload}`,
  ].join('\n');
  safeMarkup(renderMarkdown(source), '<h1>标题</h1>', '<p>正文 <strong>粗体</strong> <em>斜体</em>',
    `<code>${escaped}</code>`, '<ul><li>条目</li><li>下一项</li></ul>',
    '<ol><li>首项</li><li>次项</li></ol>', '<table>', `<td>${escaped}</td>`, `<pre><code>${escaped}</code></pre>`);
  assert.doesNotMatch(renderMarkdown(source), /<a\b|<img\b|\shref=/i);
  assert.match(renderMarkdown(source), /<span class="md-ref" title="javascript:alert\(1\)">危险<\/span>/);
});

test('renders inert references, grouped blockquotes and thematic breaks', () => {
  const html = renderMarkdown(['原文', `> **引文** [${payload}](${payload})`, '> 后续', '---', '结论', '***'].join('\n'));
  safeMarkup(html, '<p>原文</p><blockquote><p><strong>引文</strong>',
    `<span class="md-ref" title="${escaped}">${escaped}</span>`, '<br>后续</p></blockquote><hr><p>结论</p><hr>');
  assert.doesNotMatch(html, /<a\b|\shref=/i);
  assert.equal(renderMarkdown('`[ref](local)`\n[bad](unclosed'), '<p><code>[ref](local)</code><br>[bad](unclosed</p>');
  assert.equal(renderMarkdown('[工单](docs/(archive/(2026)))'), '<p><span class="md-ref" title="docs/(archive/(2026))">工单</span></p>');
  assert.match(renderMarkdown('| 表头 |\n---\n| 值 |'), /<table>[\s\S]*<td>值<\/td>/);
});

test('uses accessible decorative linear icons at 14px or 16px', () => {
  const names = ['folder', 'panelLeftClose', 'panelLeftOpen', 'panelRightClose', 'panelRightOpen', 'plus', 'messageSquare',
    'cable', 'puzzle', 'trash', 'settings', 'rotateCcw', 'sun', 'moon', 'command', 'arrowUp', 'x', 'refresh', 'checkCircle',
    'loader', 'shieldAlert', 'chevronRight', 'square', 'network', 'lock'];
  assert.deepEqual(Object.keys(icons).sort(), names.sort());
  for (const svg of Object.values(icons)) {
    assert.match(svg, /^<svg class="svg-icon icon-[\w-]+" width="(14|16)" height="\1" viewBox="0 0 24 24"/);
    assert.match(svg, /fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/);
    assert.match(svg, /aria-hidden="true" focusable="false"/);
  }
});

test('renders home, session history, streamed chat and tool reasoning as safe markup', () => {
  const home = renderWorkbench(undefined);
  assert.ok(home.includes('IUOS 协同工作台'));
  assert.ok(home.includes('hero-icon'));
  assert.doesNotMatch(home, /plant-namespace|DeepSeek Harness SDK|<img/);
  safeMarkup(renderSidebar({ tools: [1], skills: [1, 2] }, null, [session], session.id, 'workbench'),
    '新建会话', 'session-row active', '>3</span>', '运行中', 'disabled', `data-session="${escaped}"`,
    icons.plus, icons.messageSquare, icons.cable, icons.puzzle, icons.trash);
  safeMarkup(renderWorkbench(session), 'user-message', 'assistant-message', '1.2s', '思考过程',
    '正在生成', '<strong>结果</strong>', '已调用 1 个工业工具', `data-message="${escaped}"`, icons.shieldAlert, 'feedback');
  safeMarkup(renderReasoning(assistant), '异常', '26 ms', '调用参数', '结果预览', `data-detail="args-${escaped}"`);
  assert.match(renderReasoning({ tool_steps: [{ ...step, status: 'running' }, { ...step, status: 'completed' }] }), /运行中[\s\S]*已完成/);
});

test('shows live, completed and error tool summaries and a spinner before text arrives', () => {
  const done = { ...step, call_id: 'done', status: 'completed', result_preview: '{"ok":true}' };
  const active = { ...step, call_id: 'active', status: 'running', latency_ms: undefined, result_preview: undefined };
  const reply = { ...assistant, tool_steps: [done, active], content: '', error: undefined };
  const workbench = (message) => renderWorkbench({ ...session, messages: [message] });
  const live = renderReasoning(reply);
  safeMarkup(live, 'reasoning-summary is-live', '总计 <code>2</code> 步', '26 ms', '正在执行第 2 步',
    'step-index">#1', 'step-index">#2', '{\n  &quot;ok&quot;: true\n}', icons.loader);
  const waiting = workbench(reply);
  safeMarkup(waiting, 'reasoning-link is-live', '正在执行第 2 步', icons.loader,
    '在右侧边栏查看推理轨迹 →', '正在思考与查询现场数据…');
  assert.doesNotMatch(workbench({ ...reply, tool_steps: [] }), /reasoning-link/);
  const complete = { ...reply, streaming: false, tool_steps: [done, { ...done, call_id: 'second' }] };
  assert.match(renderReasoning(complete), /reasoning-summary is-complete[\s\S]*52 ms/);
  assert.ok(workbench(complete).includes(icons.checkCircle));
  const failed = renderReasoning({ ...reply, tool_steps: [step, active] });
  safeMarkup(failed, 'reasoning-summary is-error', '1 步异常', '正在执行第 2 步', icons.shieldAlert);
});

test('model forms escape settings and show a password input with a masked preview', () => {
  safeMarkup(renderModelStatus(config), '已配置', icons.settings);
  safeMarkup(renderModelModal(config), '自定义兼容接口', '<option selected>anthropic-messages',
    `name="base_url" required value="${escaped}"`, 'type="password"', `placeholder="${escaped}"`, 'name="clear_api_key"');
  assert.doesNotMatch(renderModelModal(null), /clear_api_key/);
  assert.match(renderCommandPalette('Ring-0'), /data-action="audit"/);
  assert.match(renderCommandPalette(payload), /没有匹配的命令/);
});

test('renders adapters with health and counts and escapes skill and tool catalog fields', () => {
  const keys = ['order', 'process', 'execution', 'schedule', 'telemetry', 'control'];
  const codes = ['ERP', 'CAPP', 'MES', 'APS', 'SCADA', 'PLC'];
  const catalog = {
    adapters: keys.map((key, index) => ({ key, code: codes[index], name: payload, software: payload, protocol: payload, endpoint: payload })),
    tools: [{ name: 'iuos_snapshot', title: payload, description: payload }],
    skills: [{ name: 'fault-recovery', title: payload, description: payload, path: payload }],
  };
  const health = { ok: false, ring0_chain_valid: true, adapters: Object.fromEntries(keys.map((key) =>
    [key, { ready: key !== 'control', detail: payload }])) };
  const html = renderAdaptersView(catalog, health, { ...plant, orders: { a: {}, b: {} }, telemetry: [{}] });
  safeMarkup(html, ...codes, '工单 2 条', '遥测样本 1 条', '在线', '离线', 'tag protocol', 'class="endpoint"');
  assert.equal((html.match(/adapter-card/g) ?? []).length, 6);
  assert.match(renderHealth(health), /5\/6 在线 · Ring-0 正常/);
  assert.match(renderHealth({ ...health, ring0_chain_valid: false }), /Ring-0 异常/);
  safeMarkup(renderSkillsView(catalog), '已安装的 SOP 技能', 'MCP 工具 · 1 项', 'tag good">SOP 技能', '>MCP 工具</span>',
    '<code>iuos_snapshot</code>', '<code>fault-recovery</code>');
});

test('shows the newest telemetry and flags an overheated spindle', () => {
  const resources = {
    r0: { resource_id: 'R0', dimension: 'equipment', role: 'mill', capacity: 1, state: 'stopped',
      capabilities: [payload, 'cutting'], metrics: { spindle_temp_c: 30, power_kw: 4, cycle_time_min: 12 } },
  };
  const telemetry = [
    { resource_id: 'R0', observed_at: now, state: 'running', measurements: { spindle_temp_c: 92, power_kw: 5 } },
    { resource_id: 'R0', observed_at: '2026-11-30T07:00:00Z', state: 'idle', measurements: { spindle_temp_c: 10 } },
    { resource_id: payload, observed_at: payload, state: 'idle', measurements: {} },
  ];
  const html = renderResources({ ...plant, resources, telemetry }, 78);
  safeMarkup(html, 'resource bad', '运行中', '92 °C', '5 kW', '12 min', '主轴过热',
    'tag">cutting', 'tag good">SCADA', 'temperature-track bad', 'aria-valuenow="100"', 'width: 100%');
  assert.doesNotMatch(html, /10 °C/);
});

test('distinguishes absent equipment telemetry and orders samples by instant and quality', () => {
  const resource = { resource_id: 'R0', dimension: 'equipment', role: 'mill', capacity: 1,
    state: 'degraded', capabilities: [], metrics: {} };
  const resources = { r0: resource };
  const row = (observed_at, t) => ({ resource_id: 'R0', observed_at, state: 'idle', measurements: { spindle_temp_c: t } });
  const earlier = row('2026-11-30T08:01:00+08:00', 20), later = row('2026-11-30T08:00:00Z', 39);
  assert.match(renderResources({ ...plant, resources }, 78), /缺少遥测/);
  assert.match(renderResources({ ...plant, resources, telemetry: [later, earlier] }, 78), /39 °C/);
  for (const telemetry of [[later, row('', 35)], [row('', 35), later]]) {
    assert.match(renderResources({ ...plant, resources, telemetry }, 78), /遥测过期/);
  }
  const fault = { resource_id: 'R0', state: 'degraded', missing_telemetry: true };
  assert.match(renderOperations({ ...plant, diagnostics: { ...diagnostics, allocation_faults: [fault] } }), /缺少遥测/);
});

test('shows the last sync time for cached plant readings', () => {
  const cached = { ...plant, snapshot_cached: true, synced_at: now };
  for (const html of [renderResources(cached, 78), renderOperations(cached)]) {
    assert.ok(html.includes('上次完整快照'));
    assert.ok(html.includes(new Date(now).toLocaleString('zh-CN')));
  }
  const badDate = renderResources({ ...cached, synced_at: 'not-a-date' }, 78);
  assert.ok(badDate.includes('not-a-date') && !badDate.includes('Invalid Date'));
});

test('scales the temperature bar and handles missing or invalid readings', () => {
  const meter = (spindle_temp_c, limit = 80) => renderResources({ ...plant, telemetry: [
    { resource_id: 'R0', observed_at: now, state: 'running', measurements: { spindle_temp_c } },
  ] }, limit);
  assert.match(meter('40'), /temperature-track good[\s\S]*width: 50%/);
  assert.match(meter(72), /temperature-track warn[\s\S]*width: 90%/);
  assert.match(meter(80), /temperature-track bad[\s\S]*width: 100%/);
  assert.match(meter(-10), /temperature-track good[\s\S]*width: 0%/);
  for (const html of [meter(payload), meter(undefined), meter(40, 0)]) assert.doesNotMatch(html, /temperature-track/);
});

test('renders diagnostic alerts, orders, schedules and executions as text', () => {
  const html = renderOperations({
    orders: { a: { order_id: 'Order A', item_id: payload, quantity: 4, due_at: now } },
    schedules: { b: { order_id: payload, operation_id: payload, resource_ids: [payload], starts_at: now, ends_at: now } },
    executions: { c: { order_id: payload, operation_id: payload, state: payload, completed_quantity: 2, resource_id: payload } },
    diagnostics: { ...diagnostics, allocation_faults: [{ order_id: 'Order A', operation_id: 'mill', resource_id: 'R0', overheated: true }] },
  });
  safeMarkup(html, 'R0 · 主轴过热', '生产订单', 'APS 排程', 'MES 生产执行');
});

test('renders the audit result and all three hash-chain digests', () => {
  const html = renderAudit([{ seq: 2, timestamp: now, actor: payload, action: 'approval.resolved',
    subject_id: payload, entry_hash: 'entry-digest', prev_hash: 'prev-digest', payload_digest: 'payload-digest' }], false);
  safeMarkup(html, '校验失败', '#2', 'approval.resolved', 'entry-digest', 'prev-digest', 'payload-digest');
  assert.match(html, /<details.*SHA-256/);
});
