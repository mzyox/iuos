import { escapeHtml } from './markdown.ts';
import { renderMaterials } from './render_materials.ts';
import { renderExecutions } from './render_executions.ts';
import { reportVerdict, reviewFields } from './render_reports.ts';
import type { ApprovalStatus, ApprovalTicket, AuditEntry, Catalog, Diagnostics, Health, PlantState, Resource, SagaProgressEvent, SagaStatus, ScheduleWindow, Telemetry } from './types.ts';

const resourceStates: Record<string, string> = {
  idle: '空闲', running: '运行中', degraded: '降级', stopped: '停机', maintenance: '维护中', locked: '已锁定',
};
const dimensions: Record<string, string> = {
  equipment: '设备', human: '人力', material: '物料', energy: '能源', time: '时间', space: '空间',
};
const approvalStatuses: Record<ApprovalStatus, string> = {
  pending: '待审批', dispatching: '正在处理审批', committed: '已下发', rejected: '已拒绝', rolled_back: '已回滚',
  recovery_required: '需要恢复', expired: '已过期',
};

export function isExpired(ticket: ApprovalTicket, nowMs = Date.now()): boolean {
  return ticket.status === 'expired'
    || (ticket.status === 'pending' && Number.isFinite(ticket.expires_at_unix) && nowMs >= ticket.expires_at_unix * 1000);
}

export function approvalStatus(ticket: ApprovalTicket, nowMs = Date.now()): string {
  if (isExpired(ticket, nowMs)) return approvalStatuses.expired;
  return reportVerdict(ticket) || (approvalStatuses[ticket.status] ?? ticket.status);
}

function localTime(value: string, timeZone?: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value || '—' : date.toLocaleString('zh-CN', { timeZone });
}

function timestamp(value: string): string {
  return escapeHtml(localTime(value));
}

function empty(message: string): string {
  return `<p class="empty">${escapeHtml(message)}</p>`;
}

function pill(label: string, tone: 'quiet' | 'good' | 'warn' | 'bad' = 'quiet'): string {
  return `<span class="pill ${tone}">${escapeHtml(label)}</span>`;
}

export function onlineCount(health: Health | null): number {
  return Object.values(health?.adapters ?? {}).filter((adapter) => adapter.ready).length;
}

export function renderHealth(health: Health | null): string {
  const total = Object.keys(health?.adapters ?? {}).length;
  const label = health ? `${onlineCount(health)}/${total} 在线 · Ring-0 ${health.ring0_chain_valid ? '正常' : '异常'}` : '内核未连接';
  const tone = !health?.ring0_chain_valid ? 'bad' : health.ok && onlineCount(health) === total ? 'good' : 'warn';
  return `<span class="health-readout ${tone}">${label}</span>`;
}

function metricNumber(value: unknown): number | undefined {
  const number = typeof value === 'string' && value.trim() ? Number(value) : value;
  return typeof number === 'number' && Number.isFinite(number) ? number : undefined;
}

function metric(value: unknown, unit: string): string {
  const number = metricNumber(value);
  return number === undefined ? '—'
    : `${escapeHtml(new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(number))} ${unit}`;
}

function temperatureBar(temperature: number | undefined, limit: number, hot: boolean): string {
  if (temperature === undefined || !Number.isFinite(limit) || limit <= 0) return '';
  const percent = Math.max(0, Math.min(100, temperature / limit * 100));
  const tone = hot || percent >= 100 ? 'bad' : percent >= 80 ? 'warn' : 'good';
  return `<div class="temperature-track ${tone}" role="meter" aria-label="主轴温度"
    aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}" aria-valuetext="${metric(temperature, '°C')} · 上限 ${metric(limit, '°C')}">
    <span style="width: ${percent}%"></span></div>`;
}

function observationTime(value: string): number {
  const time = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value) ? Date.parse(value) : NaN;
  if (!Number.isFinite(time)) return Infinity;
  const fraction = value.match(/\.(\d+)/)?.[1] ?? '';
  return time * 1000 + Number(fraction.padEnd(6, '0').slice(3, 6));
}

function resourceCard(resource: Resource | undefined, sample: Telemetry | undefined, limit: number, alarm: boolean): string {
  const metrics = { ...resource?.metrics, ...sample?.measurements };
  const missing = !sample && resource?.dimension === 'equipment';
  const stale = Boolean(sample && (sample.measurements.stale || !Number.isFinite(observationTime(sample.observed_at))));
  const state = stale ? 'degraded' : (sample?.state ?? resource?.state ?? '');
  const temperature = metricNumber(metrics.spindle_temp_c);
  const hot = alarm || (temperature !== undefined && temperature > limit);
  const tone = hot || state === 'stopped' ? 'bad' : stale ? 'warn' : state === 'running' ? 'good' : state === 'idle' ? 'quiet' : 'warn';
  const power = metrics.power_kw == null ? metric(metrics.power_w, 'W') : metric(metrics.power_kw, 'kW');
  return `<article class="card resource ${tone}">
    <div class="card-heading"><h3>${escapeHtml(resource?.resource_id ?? sample?.resource_id)}</h3>
      ${pill(missing ? '缺少遥测' : stale ? '遥测过期' : (resourceStates[state] ?? state), missing ? 'warn' : tone)}</div>
    ${resource ? `<p>${escapeHtml(dimensions[resource.dimension] ?? resource.dimension)} ·
      ${escapeHtml(resource.role)} · 容量 ${escapeHtml(resource.capacity)}</p>` : ''}
    <dl class="metrics"><div class="spindle">
      <dt>主轴温度 ${hot ? pill('主轴过热', 'bad') : ''}</dt>
      <dd>${metric(temperature, '°C')}${temperatureBar(temperature, limit, hot)}</dd></div>
      <div><dt>功率</dt><dd>${power}</dd></div>
      <div><dt>节拍</dt><dd>${metric(metrics.cycle_time_min, 'min')}</dd></div></dl>
    ${resource?.capabilities.length ? `<div class="tag-list">${resource.capabilities.map((value) => `<span class="tag">${escapeHtml(value)}</span>`).join('')}</div>` : ''}
    ${sample ? `<div class="resource-source"><span class="tag ${stale ? 'warn' : 'good'}">${stale ? 'SCADA 过期' : 'SCADA'}</span><small>${timestamp(sample.observed_at)}</small></div>` : ''}
  </article>`;
}

function snapshotNotice(state: PlantState | null): string {
  return state?.snapshot_cached
    ? `<p role="status">正在处理厂区操作，显示上次完整快照（${timestamp(state.synced_at)}）。</p>`
    : '';
}

export function renderResources(state: PlantState, limit: number): string {
  if (!state.telemetry.length && state.planning?.lines && Object.keys(state.planning.lines).length) {
    const rows = Object.entries(state.planning.lines).map(([id, line]) =>
      [id, state.resources[id]?.role || line.stage, line.cycle_s, line.capacity, line.initial_setup]);
    return `${snapshotNotice(state)}<h3>产线与设备资源</h3>
      ${table(['资源', '工段 / 角色', '节拍（秒）', '班次容量', '初始状态'], rows, '暂无产线或设备资源。')}
      <p>计划数据 · 现场遥测尚未接入</p>`;
  }
  const latest = new Map<string, Telemetry>();
  for (const sample of state.telemetry) {
    const prior = latest.get(sample.resource_id);
    const observed = observationTime(sample.observed_at);
    const previous = prior ? observationTime(prior.observed_at) : -Infinity;
    if (observed > previous || (observed === previous && (!prior?.measurements.stale || sample.measurements.stale))) {
      latest.set(sample.resource_id, sample);
    }
  }
  const resources = new Map(Object.values(state.resources).map((item) => [item.resource_id, item]));
  const ids = new Set([...resources.keys(), ...latest.keys()]);
  const alarms = new Set(state.diagnostics.allocation_faults.filter((fault) => fault.overheated).map((fault) => fault.resource_id));
  const cards = [...ids].map((id) => resourceCard(resources.get(id), latest.get(id), limit, alarms.has(id)));
  return snapshotNotice(state) + (cards.length ? `<div class="resource-grid">${cards.join('')}</div>` : empty('暂无 6R 资源或遥测数据。'));
}

function table(columns: string[], rows: unknown[][], message: string): string {
  if (!rows.length) return empty(message);
  const headings = columns.map((column) => `<th scope="col">${escapeHtml(column)}</th>`).join('');
  const body = rows.map((row) => `<tr>${row.map((value) => `<td>${escapeHtml(value)}</td>`).join('')}</tr>`).join('');
  return `<div class="table-scroll"><table><thead><tr>${headings}</tr></thead><tbody>${body}</tbody></table></div>`;
}

function renderDiagnostics(diagnostics: Diagnostics): string {
  const alerts = [
    ...diagnostics.allocation_faults.map((fault) =>
      `${fault.order_id} / ${fault.operation_id} · ${fault.resource_id} · ${fault.overheated ? '主轴过热' : fault.missing_telemetry ? '缺少遥测' : fault.stale ? '遥测过期' : resourceStates[fault.state] ?? fault.state}`),
    ...diagnostics.process_version_drift.map((drift) =>
      `${drift.order_id}${drift.operation_id ? ' / ' + drift.operation_id : ''} · ${drift.source} 版本 ${drift.observed_version}（预期 ${drift.expected_version}）`),
    ...diagnostics.capability_gaps.map((gap) =>
      `${gap.order_id}${gap.operation_id ? ` / ${gap.operation_id}` : ''} · ${gap.reason ?? [
        `缺少角色 ${gap.missing_roles?.join('、') || '—'}`,
        `所需能力 ${gap.required_capabilities?.join('、') || '—'}`,
      ].join(' · ')}`),
  ];
  return alerts.length ? `<ul class="alerts">${alerts.map((alert) => `<li>${escapeHtml(alert)}</li>`).join('')}</ul>`
    : empty('暂无诊断告警。');
}

export function renderOperations(state: PlantState): string {
  const clock = (value: string) => value ? localTime(value, state.planning?.timezone) : '—';
  const orders = Object.values(state.orders).map((order) => [order.order_id, order.item_id, order.quantity, clock(order.due_at)]);
  const scheduleRows = (items?: Record<string, ScheduleWindow>) =>
    Object.values(items ?? {}).map((row) => [row.order_id, row.operation_id, row.resource_ids.join('、'), clock(row.starts_at), clock(row.ends_at)]);
  const columns = ['订单', '工序', '资源', '开始时间', '结束时间'];
  const orderTable = `<h3>生产订单</h3>${table(['订单', '物料', '数量', '交期'], orders, '暂无生产订单。')}`;
  const plan = state.planning?.candidate_plan;
  const opening = Object.entries(state.planning?.opening_buffers ?? {}).map(([id, count]) =>
    `${escapeHtml(id)} ${escapeHtml(count)} 件`);
  const summary = plan ? `<p>完工耗时 ${escapeHtml(plan.makespan_s)} 秒 · 换型代价 ${escapeHtml(plan.total_cost)} 点 · ${plan.verified ? "已校验排程规则" : "待独立校验"}</p>` : '';
  return `${snapshotNotice(state)}${orderTable}
    ${opening.length ? '<p>期初在制缓冲 · ' + opening.join(' · ') + '</p>' : ''}
    ${state.planning ? renderMaterials(state.planning, table) : ''}
    <h3>候选排程</h3>${summary}
    ${table(columns, scheduleRows(plan?.schedules), '暂无候选排程。')}
    <h3>诊断告警</h3>${renderDiagnostics(state.diagnostics)}
    <h3>APS 排程 · 已下发 ${Object.keys(state.schedules).length} 条</h3>
    ${table(columns, scheduleRows(state.schedules), '暂无已下发排程。')}
    ${renderExecutions(state)}`;
}

export function renderAudit(entries: AuditEntry[], chainValid: boolean | undefined): string {
  const chain = chainValid === undefined ? pill('尚未校验') : chainValid ? pill('校验通过', 'good') : pill('校验失败', 'bad');
  const trace = [...entries].reverse().map((entry) => `<li class="card audit-entry">
    <div class="card-heading"><h3>#${escapeHtml(entry.seq)} · ${escapeHtml(entry.action)}</h3><small>${timestamp(entry.timestamp)}</small></div>
    <p>${escapeHtml(entry.actor)} · ${escapeHtml(entry.subject_id)}</p>
    <details data-detail="audit-${escapeHtml(entry.seq)}"><summary>SHA-256 摘要</summary><dl class="fields">
      <dt>本条</dt><dd><code>${escapeHtml(entry.entry_hash)}</code></dd>
      <dt>上一条</dt><dd><code>${escapeHtml(entry.prev_hash)}</code></dd>
      <dt>载荷</dt><dd><code>${escapeHtml(entry.payload_digest)}</code></dd>
    </dl></details></li>`);
  return `<div class="card-heading"><h3>Ring-0 哈希链</h3>${chain}</div>
    ${trace.length ? `<ol class="stack">${trace.join('')}</ol>` : empty('暂无审计记录。')}`;
}

export function renderAdaptersView(catalog: Catalog | null, health: Health | null, state: PlantState | null): string {
  const counts: Record<string, [string, number]> = state ? {
    order: ['工单', Object.keys(state.orders).length], process: ['工艺', Object.keys(state.processes).length],
    schedule: ['排程', Object.keys(state.schedules).length], execution: ['执行', Object.keys(state.executions).length],
    telemetry: ['遥测样本', state.telemetry.length], control: ['控制器记录', Object.keys(state.control).length],
  } : {};
  if (!catalog) return empty('尚未读取适配器目录。');
  const cards = catalog.adapters.map((adapter) => {
    const status = health?.adapters[adapter.key];
    const count = counts[adapter.key];
    return `<article class="card adapter-card">
      <div class="card-heading"><div class="adapter-identity"><span class="tag adapter-code">${escapeHtml(adapter.code)}</span><h3>${escapeHtml(adapter.name)}</h3></div>
        ${status ? pill(status.ready ? '在线' : '离线', status.ready ? 'good' : 'bad') : pill('未探测')}</div>
      <div class="tag-list"><span class="tag">${escapeHtml(adapter.software)}</span><span class="tag protocol">${escapeHtml(adapter.protocol)}</span></div>
      <code class="endpoint">${escapeHtml(adapter.endpoint || '未配置端点')}</code>
      <footer><p>${escapeHtml(status?.detail || '暂无健康详情')}</p>
        ${count ? `<small>${escapeHtml(count[0])} ${escapeHtml(count[1])} 条</small>` : ''}</footer>
    </article>`;
  });
  return `${snapshotNotice(state)}<div class="catalog-grid adapter-grid">${cards.join('')}</div>`;
}

export function renderSkillsView(catalog: Catalog | null): string {
  if (!catalog) return empty('尚未读取技能与工具目录。');
  const cards = (items: Catalog['skills'] | Catalog['tools'], label: string, tone = '') => items.map((item) => `<article class="card library-card">
    <div class="library-head"><span class="tag ${tone}">${label}</span>${item.title && item.title !== item.name ? `<code>${escapeHtml(item.name)}</code>` : ''}</div>
    <h3>${escapeHtml(item.title || item.name)}</h3><p>${escapeHtml(item.description)}</p>
    ${'path' in item ? `<small><code>${escapeHtml(item.path)}</code></small>` : ''}
  </article>`).join('');
  return `<h2>已安装的 SOP 技能</h2><div class="catalog-grid">${cards(catalog.skills, 'SOP 技能', 'good') || empty('暂无已安装的技能。')}</div>
    <h2>MCP 工具 · ${escapeHtml(catalog.tools.length)} 项</h2><div class="catalog-grid">${cards(catalog.tools, 'MCP 工具')}</div>`;
}

export function renderApprovalQueue(tickets: ApprovalTicket[], available: boolean, nowMs = Date.now()): string {
  const active = tickets.filter((ticket) => ticket.status === 'pending' && !isExpired(ticket, nowMs));
  return `<h2 id="approval-title">待审批队列</h2>${active.length ? `<ul class="stack approval-list">${active.map((ticket) =>
    `<li><button type="button" data-ticket="${escapeHtml(ticket.approval_id)}"><code>${escapeHtml(ticket.approval_id)}</code>
      <span>${escapeHtml(approvalStatus(ticket, nowMs))} · ${escapeHtml(ticket.reason)}</span></button></li>`).join('')}</ul>`
    : empty(available ? '当前没有待审批变更。' : '暂时无法读取审批队列。')}`;
}

function renderAssumptions(ticket: ApprovalTicket): string {
  const warnings = (ticket.ad_hoc_unavailable_windows ?? []).map((w) =>
    `临时停机假设 · ${w.resource_id} · ${w.starts_at} 至 ${w.ends_at} · ${w.reason}`);
  if (ticket.allow_tardiness) warnings.push(`允许拖期 · 加权总拖期 ${ticket.total_tardiness_s} 秒`);
  for (const [id, seconds] of Object.entries(ticket.tardiness_s ?? {})) {
    if (seconds > 0) warnings.push(`逾期订单 ${id} · ${seconds} 秒`);
  }
  return warnings.length ? `<section role="alert"><h3>审批前请确认</h3><ul class="alerts">
    ${warnings.map((text) => `<li><strong>${escapeHtml(text)}</strong></li>`).join('')}</ul></section>` : '';
}

function renderSchedulePreview(ticket: ApprovalTicket): string {
  if (!ticket.operations?.length) return '';
  const duration = (op: NonNullable<ApprovalTicket['operations']>[number]) => {
    const seconds = op.duration_s || (Date.parse(op.ends_at) - Date.parse(op.starts_at)) / 1000;
    return Number.isFinite(seconds) && seconds > 0 && seconds % 60 !== 0 ? `${seconds} s` : `${op.duration_min} min`;
  };
  const rows = ticket.operations.map((op) => [op.order_id, op.operation_id, op.resource_ids.join('、'),
    `${localTime(op.starts_at, ticket.plant_timezone || undefined)} – ${localTime(op.ends_at, ticket.plant_timezone || undefined)}`, duration(op)]);
  const span = ticket.makespan_s ? `${ticket.makespan_s} s` : `${ticket.makespan_min ?? '—'} min`;
  return `<section class="approval-schedule" aria-label="排程预览">
    <div class="card-heading"><h3>排程预览</h3><span class="badge good">总工期 ${escapeHtml(span)}</span></div>
    ${table(['工单', '工序', '分配机台', ticket.plant_timezone ? `时间窗（${ticket.plant_timezone}）` : '时间窗', '时长'], rows, '')}</section>`;
}

const sagaLabels: Record<SagaStatus, [string, 'quiet' | 'good' | 'warn' | 'bad']> = {
  pending: ['待执行', 'quiet'], running: ['执行中', 'good'], committed: ['已提交', 'good'],
  rolling_back: ['正在回滚', 'warn'], rolled_back: ['已回滚', 'warn'], recovery_required: ['需要恢复', 'bad'],
};
const sagaAdapters: Record<string, string> = { schedule: 'APS 排程', execution: 'MES 执行', control: 'PLC 控制',
  inventory_reservation: '库存预留', assembly_binding: '合装绑定' };

export function renderSagaProgress(progress: SagaProgressEvent): string {
  const steps = progress.steps.map((step) => {
    const name = Object.hasOwn(sagaAdapters, step.adapter) ? sagaAdapters[step.adapter] : step.adapter;
    const target = step.adapter === 'control' && step.step_id.startsWith('control:') ? step.step_id.slice('control:'.length) : '';
    return `<li><div class="card-heading"><span>${escapeHtml(name)}${target ? ` <code>${escapeHtml(target)}</code>` : ''}</span>
      ${pill(...sagaLabels[step.status])}</div>${step.error ? `<p class="feedback">${escapeHtml(step.error)}</p>` : ''}</li>`;
  });
  return `<div class="card-heading"><h3>下发进度</h3>${pill(...sagaLabels[progress.status])}</div>
    <ul class="saga-steps">${steps.join('')}</ul>`;
}

export function renderApproval(ticket: ApprovalTicket, canDecide: boolean, nowMs = Date.now()): string {
  const fields = [['审批编号', ticket.approval_id], ['计划编号', ticket.plan_id], ['证书编号', ticket.cert_id],
    ['变更摘要', ticket.change_digest], ['原因', ticket.reason || '—']];
  if (ticket.standby_resources?.length) fields.push(['StartCycle 固定为 FALSE 的设备', ticket.standby_resources.join('、')]);
  const special = reviewFields(ticket);
  if (special) fields.push(...special);
  const label = special?.[0]?.[0].startsWith('前置恢复') ? '批准条件恢复' :
    ticket.cert_id.startsWith('prerequisite-') ? '批准前置动作' : '批准并下发';
  for (const [step, rows] of Object.entries(special ? {} : ticket.record_reconciliation ?? {})) {
    for (const [id, row] of Object.entries(rows)) {
      fields.push([`${step} · ${id} 当前记录`, JSON.stringify(row.current)], ['现场版本', row.revision ?? '—'],
        ['获批后操作', row.restore === null ? '删除此记录' : `恢复字段 ${JSON.stringify(row.restore)}`]);
    }
  }
  for (const review of Object.values(ticket.control_reconciliation ?? {})) {
    fields.push(['恢复控制器设备', review.resources.join('、')], ['将被替换的现场程序', review.observed],
      ['现场运行状态', review.runtime], ['恢复的备份程序', review.restore],
      ['恢复后运行状态', review.resume ? '运行' : '停止']);
  }
  const expired = isExpired(ticket, nowMs);
  const pending = ticket.status === 'pending' && !expired;
  const note = ticket.decision_note || (expired ? '审批已过期，请重新生成计划并提交审批。' : '');
  return `<button type="button" class="text-button" data-action="queue">← 审批队列</button>
    <div class="card-heading"><h2 id="approval-title">Ring-0 审批</h2>
      <span id="approval-verdict" class="pill ${pending ? 'warn' : ticket.status === 'committed' ? 'good' : ticket.status === 'recovery_required' ? 'bad' : 'quiet'}">${escapeHtml(approvalStatus(ticket, nowMs))}</span></div>
    <dl class="fields">${fields.map(([label, value]) => `<dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd>`).join('')}
      <dt>到期时间</dt><dd>${escapeHtml(Number.isFinite(ticket.expires_at_unix) ? new Date(ticket.expires_at_unix * 1000).toLocaleString('zh-CN') : '—')}</dd></dl>
    ${renderAssumptions(ticket)}${renderSchedulePreview(ticket)}
    ${ticket.structured_text ? `<details class="approval-program" data-detail="st-${escapeHtml(ticket.approval_id)}"><summary>查看 ST 控制程序</summary><pre><code>${escapeHtml(ticket.structured_text)}</code></pre></details>` : ''}
    <div id="saga-progress" aria-live="polite"></div>
    ${pending && canDecide ? `<form id="decision-form">
      <label>操作员<input name="actor" required maxlength="120" autocomplete="off"></label>
      <label>审批备注<textarea name="decision_note" rows="3" maxlength="2000"></textarea></label>
      <p id="decision-status" role="status"></p>
      <div class="decision-actions"><button type="submit" name="decision" value="reject" class="reject">拒绝此变更</button>
        <button type="submit" name="decision" value="approve" class="primary">${label}</button></div>
    </form>` : pending ? empty('请通过带外工作站提交审批决定。') : `<p>${escapeHtml(note)}</p>`}`;
}
