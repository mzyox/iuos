import { escapeHtml } from './markdown.ts';
import type { ApprovalTicket, PlantState, PlanningReport, ReportReview, ReportAction } from './types.ts';

const reportTitles: Record<string, string> = {
  planning: '计划与诊断', prescription: '松弛处方', robustness: '鲁棒性对照', what_if: '沙盘预演',
};
const resultTitles: Record<string, string> = {
  UNKNOWN: '未判定 · 无法证明无解', INFEASIBLE: '已证无解', NOT_RUN: '未求解', MODEL_INVALID: '模型无效',
  BASELINE_UNAVAILABLE: '历史基线不可用', UNSUPPORTED: '存在未覆盖约束', COMPLETE: '采样完成',
  NO_VERIFIED_SCENARIO: '新场景未获证', BUDGET_EXHAUSTED: '预算用尽', PROVEN_MINIMUM: '授权范围内已证最小',
  FIDELITY_ERROR: '输入保真检查失败', FAILED: '分析失败', INVALID_INPUT: '输入无效',
};
const reportTargets: Record<string, string> = { inventory_reservation: '库存预留', assembly_binding: '合装绑定' };

function labelFor(labels: Record<string, string>, key: string) {
  return Object.hasOwn(labels, key) ? labels[key] : key;
}
function reportSeconds(seconds: number | undefined) {
  return Number.isFinite(seconds) ? new Date(seconds! * 1000).toLocaleString('zh-CN') : '—';
}
function reportRate(value?: number | null) {
  return typeof value === 'number' && Number.isFinite(value) ? (value * 100).toFixed(1) + '%' : '—';
}
function actionText(row: ReportAction): string {
  const p = row.payload;
  const subject = [p.order_id, p.operation_instance_id, p.unit_id].filter(Boolean).join(' / ');
  const detail = row.target === 'inventory_reservation'
    ? [p.warehouse_id, p.material_id, p.lot_id, p.quantity, p.stock_uom].filter(v => v != null).join(' · ')
    : `${p.slot_id ?? '—'} · ${p.previous_child_unit_id ?? '未绑定'} → ${p.new_child_unit_id ?? '—'}`;
  return [subject, detail, row.operation].filter(Boolean).join(' · ');
}

export function reviewFields(ticket: ApprovalTicket): string[][] | null {
  const review = ticket.record_reconciliation as ReportReview | undefined;
  if (review?.prerequisite) return [['二次批准 · 前置票据', review.prerequisite], ['核对事项', '请核对新快照、新方案及独立证书。']];
  if (!review || !(review.actions || review.prerequisite_recovery)) return null;
  const restoring = Boolean(review.prerequisite_recovery);
  const rows = restoring ? [['前置恢复 · 原票据', review.original_approval_id ?? '—']] :
    [['前置动作 · 仅本次批准', '完成后须重新排程、验证并二次批准。'], ['源证书', review.source_cert_id ?? '—'],
      ['保留责任人', review.owner ?? '—'], ['保留至', reportSeconds(review.retain_until_unix)]];
  for (const a of review.prerequisite_recovery ?? review.actions ?? []) rows.push([labelFor(reportTargets, a.target), actionText(a)]);
  return rows;
}

export function reportVerdict(ticket: ApprovalTicket): string {
  const review = ticket.record_reconciliation as ReportReview | undefined;
  if (ticket.status === 'pending') {
    if (review?.prerequisite_recovery) return '待批准恢复';
    if (review?.prerequisite) return '待二次批准';
    if (review?.actions) return '待前置批准';
  }
  if (ticket.status !== 'committed') return '';
  if (ticket.cert_id.startsWith('prerequisite-') && review?.actions?.length) return '前置动作已回读';
  const receipts = ticket.receipts ?? [];
  const required = ['schedule', 'execution', ...(ticket.structured_text ? ['control'] : [])];
  return required.every(k => receipts.some(r => r.adapter === k && Object.keys(r.after_versions ?? {}).length))
    ? '已提交且回读' : '已提交 · 回读不全';
}

function evidenceContent(row: PlanningReport) {
  const e = escapeHtml;
  const lines = [`快照 ${row.snapshot_id ?? '不可用'}`, row.plan_id, row.run_id].filter(Boolean);
  if (row.certificate) lines.push(`${row.certificate.verified ? '已获证' : '未获证'} · ${row.certificate.cert_id} · ${row.certificate.smt_status}`);
  if (row.feasible) {
    lines.push(`候选 · ${row.makespan_s} 秒 · 物料认领 ${row.material_claim_count} 项`);
    if (row.pending_action_count || row.assembly_changes) lines.push('待前置动作 · 尚未授权派工');
    else if (!row.candidate_dispatch_executable) lines.push('仅供分析 · 不可派工');
  }
  if (row.proof_level === 'sufficient') lines.push('充分冲突集 · 不保证最小');
  if (row.baseline_plan_id) lines.push(`基线 ${row.baseline_plan_id}`);
  if (row.comparison_unavailable) lines.push(`无法比较 · ${row.comparison_unavailable}`);
  if (row.pending_kinds?.includes('warehouse_lot_reservation')) lines.push('待库存预留');
  if (row.pending_kinds?.includes('assembly_rebinding')) lines.push('待合装绑定');
  if (row.conflict_count) lines.push(`冲突 ${row.conflicts?.length} / ${row.conflict_count}`);
  if (row.shortage_count) lines.push(`物料缺口 ${row.shortages?.length} / ${row.shortage_count}`);
  if (row.batch_count) lines.push(`批生产 ${row.production_batches?.length} / ${row.batch_count}`);
  for (const a of row.conflicts ?? []) lines.push(`冲突 · ${a.constraint} · ${a.object_id ?? '—'}`);
  for (const [k, v] of Object.entries(row.unsupported ?? {})) lines.push(`未覆盖 · ${k} · ${v.join('、')}`);
  for (const a of row.shortages ?? []) lines.push(`${a.item} · 缺 ${a.shortage_qty} · ${a.orders?.join('、')} · 最晚领用 ${a.latest_consume_s} 秒`);
  for (const b of row.production_batches ?? []) {
    lines.push(`批生产 ${b.batch_id} · ${b.resource_id ?? '—'} · 释放 ${b.release_s} 秒`);
    lines.push(`成员 ${b.member_instance_ids.length} / ${b.member_count} · ${b.member_instance_ids.join('、')}`);
  }
  if (row.kind === 'prescription') {
    lines.push(`已检查 ${row.evaluated ?? 0} / ${row.domain_size ?? '—'} · ${row.top_k_proven ? '前 K 项已证' : '排序未完全获证'}`);
    for (const item of row.prescriptions ?? []) {
      lines.push(`${item.rank_proven ? '已证排序' : '建议'} · ${item.certificate?.cert_id ?? '缺少证书'}`);
      for (const a of item.actions) lines.push(`${a.kind} · ${a.object_id} · 调整 ${a.delta_s} 秒`);
    }
  }
  if (row.kind === 'robustness') {
    lines.push(`样本对 ${row.completed_pairs ?? 0} / ${row.requested_pairs ?? '—'} · ${row.sampling_version ?? '未采样'}`);
    for (const key of ['original', 'hardened'] as const) {
      const stats = row[key];
      if (stats) lines.push(`${key === 'original' ? '原方案' : '加固方案'} · 准时 ${reportRate(stats.on_time?.rate)} · 阻塞 ${reportRate(stats.blocked?.rate)} · 工期 P90 ${stats.makespan_s?.p90 ?? '—'} 秒 · 截尾 ${stats.censored_samples ?? '—'}`);
    }
    if (row.scenario_cert) lines.push(`场景证书 ${row.scenario_cert}`);
  }
  if (row.detail_truncated) lines.push('明细超出保留上限');
  if (row.kind !== 'planning') lines.push('场景结果 · 不可派工');
  const coverage = Object.entries(row.coverage ?? {}).map(([name, c]) =>
    `<li>${e(name)} · ${e(c.maturity)}<br>求解 ${e(c.solver)} · 验证 ${e(c.verifier)} · 孪生 ${e(c.twin)}` +
    (c.admission_scope ? `<br>适用范围　${e(c.admission_scope)}` : '') + '</li>');
  return lines.map(line => `<p>${e(line)}</p>`).join('') + (coverage.length ?
    `<details data-detail="coverage-${e(row.report_id)}"><summary>覆盖注册表 · ${e(row.coverage_version)}</summary><ul>${coverage.join('')}</ul></details>` : '');
}

function reportCard(row: PlanningReport) {
  const e = escapeHtml;
  return `<details class="card" data-detail="${e(row.report_id)}">
    <summary>${e(labelFor(reportTitles, row.kind))} · ${e(labelFor(resultTitles, row.status))}
      ${row.stale ? '<span class="pill warn">已陈旧</span>' : ''}</summary>
    <code>${e(row.report_id)}</code>${evidenceContent(row)}</details>`;
}

function currentEvidence(state: PlantState) {
  const plan = state.planning?.candidate_plan;
  if (!plan) return '';
  const e = escapeHtml, stats = plan.stability_metrics;
  const rows = (plan.lexicographic_stages ?? []).map(s =>
    `<li>${e(s.stage_name)} · ${e(s.status)} · 值 ${e(s.objective_value ?? '—')} · 界 ${e(s.best_bound ?? '—')}</li>`);
  const pending = plan.pending_external_actions?.length || plan.assembly_rebindings?.length;
  const lots = plan.material_lot_allocations ?? [];
  return `<article class="card"><h3>${plan.verified ? '已获证' : '候选 · 待独立验证'}${pending ? ' · 待前置动作' : ''}</h3>
    <code>${e(plan.plan_id)}</code>${plan.dispatch_executable === false ? '<p class="warn">不可直接派工</p>' : ''}
    <p>物料认领 ${e(lots.length)} 项 · 预留结果请核对前置票据</p>
    ${lots.slice(0, 12).map(l => `<p>${e(l.order_id)} · ${e(l.supply_id)} × ${e(l.allocated_quantity)}</p>`).join('')}
    ${plan.has_baseline && stats ? `<p>可比工序 ${e(stats.comparable_instances_count)} · 保留率 ${reportRate(stats.plan_retention_rate)}
      · 改派 ${e(stats.resource_reassignments_count)} · 开工偏移合计 ${e(stats.start_time_shift_l1_s)} 秒</p>` : '<p>缺少可比基线</p>'}
    ${rows.length ? `<h4>词典序目标</h4><ol>${rows.join('')}</ol>` : ''}</article>`;
}

export function renderReports(state: PlantState) {
  const page = state.reports, e = escapeHtml;
  const alerts = (state.retention_alerts ?? []).map(a =>
    `<p class="warn">${a.deadline_elapsed ? '保留期限已过 · 请核查' : '前置动作已保留'} · ${e(a.owner)} · ${e(reportSeconds(a.retain_until_unix))} · ${e(a.approval_id)}</p>`);
  const tickets = [...(state.recent_approvals ?? [])].reverse().map(t => {
    const actions = (t.record_reconciliation as ReportReview | undefined)?.actions ?? [];
    const labels = actions.map(a => labelFor(reportTargets, a.target));
    return `<li>${e(reportVerdict(t) || labelFor({ rejected: '已拒绝', rolled_back: '已回滚', recovery_required: '需要恢复',
      expired: '已过期', pending: '待批准', dispatching: '正在执行' }, t.status))} · ${e(t.approval_id)}
      <p>${e([...labels, ...(t.receipts ?? []).map(r => r.adapter)].join(' · '))}</p></li>`;
  });
  const pager = (n: number, title: string) => `<button type="button" data-action="report-page" data-offset="${e(n)}">${title}</button>`;
  return `<section class="report-stack"><h3>排程证据 · 只读</h3>${state.snapshot_cached ? '<p class="warn">缓存快照 · 请刷新后核对</p>' : ''}
    ${currentEvidence(state)}${alerts.join('')}
    ${tickets.length ? `<details class="card" data-detail="tickets"><summary>审批与回读 · ${tickets.length}</summary><ul>${tickets.join('')}</ul></details>` : ''}
    <div class="card-heading"><h3>会话报告 · ${e(page?.total ?? 0)}</h3><button type="button" data-action="report-page" data-offset="0">最新</button></div>
    ${page?.items?.length ? page.items.map(reportCard).join('') : '<p class="empty">暂无报告。</p>'}
    <div class="card-heading">${page?.offset ? pager(Math.max(0, page.offset - page.limit), '上一页') : ''}
      ${page?.next_offset != null ? pager(page.next_offset, '下一页') : ''}</div></section>`;
}
