import { escapeHtml } from './markdown.ts';
import { renderWhatIfMetrics, renderWhatIfCauses } from './render_what_if_metrics.ts';
import { renderWhatIfPlayback } from './render_what_if_tracks.ts';
import type { WhatIfRun, WhatIfScreen } from './what_if_types.ts';

function forecastSelectors(screen: WhatIfScreen): string {
  const selected = screen.selectedRunId ?? screen.run?.run_id, draft = screen.draft ?? {};
  const runs = screen.runs.map(summary => {
    const label = [summary.title || summary.plan_id || summary.run_id, summary.created_at].join(' · ');
    return `<option value="${escapeHtml(summary.run_id)}" ${selected === summary.run_id ? 'selected' : ''}>${escapeHtml(label)}</option>`;
  }).join('');
  const plans = screen.plans.map(plan => `<option value="${escapeHtml(plan.plan_id)}" ${draft.plan_id === plan.plan_id ? 'selected' : ''}>
    ${escapeHtml(plan.label)} · ${escapeHtml(plan.plan_id)} · ${escapeHtml(plan.snapshot_id)}</option>`).join('');
  return `<div class="forecast-picker"><label for="what-if-run">已有预演</label>
    <select id="what-if-run" ${!runs || screen.busy ? 'disabled' : ''}>${runs || '<option>暂无预演会话</option>'}</select></div>
    <form id="what-if-form" class="forecast-create"><div class="forecast-picker"><label for="what-if-plan">候选排程</label>
    <select id="what-if-plan" name="plan_id" required ${plans ? '' : 'disabled'}>${plans || '<option>暂无可预演的候选排程</option>'}</select>
    <button type="submit" class="primary" ${!plans || screen.busy ? 'disabled' : ''}>${screen.busy ? '正在读取…' : '发起预演'}</button></div>
    <details data-detail="what-if-assumptions"><summary>扰动假设（可选）</summary><div class="forecast-fields">
    <label for="what-if-windows">临时设备停机窗 · JSON 数组<textarea id="what-if-windows" name="ad_hoc_unavailable_windows" rows="2"
      spellcheck="false" placeholder='[{"resource_id":"…","start_s":0,"end_s":60}]'>${escapeHtml(draft.ad_hoc_unavailable_windows)}</textarea></label>
    <label for="what-if-delays">物料晚到秒数 · 批次 ID 与秒数<textarea id="what-if-delays" name="material_delays" rows="2"
      spellcheck="false" placeholder='{"批次 ID":300}'>${escapeHtml(draft.material_delays)}</textarea></label>
    <label for="what-if-horizon">预演时长（秒）<input id="what-if-horizon" name="horizon_s" type="number"
      min="0" step="1" placeholder="沿用班次时长" value="${escapeHtml(draft.horizon_s)}"></label></div></details></form>`;
}

function forecastStale(run: WhatIfRun): boolean {
  return run.stale_simulation === true || run.status === 'STALE_SIMULATION';
}

function forecastWarning(run?: WhatIfRun): string {
  if (!run || !forecastStale(run)) return '';
  return `<aside class="forecast-alert" role="alert"><strong>预演已过期 · STALE_SIMULATION</strong>
    <p>现场已偏离本次预演的冻结快照。请基于最新现场状态重新排程并预演。</p>
    <ul>${run.stale_reasons.map(reason => `<li><code>${escapeHtml(reason)}</code></li>`).join('')}</ul></aside>`;
}

function forecastHandoff(run: WhatIfRun, screen: WhatIfScreen): string {
  const reason = forecastStale(run) ? '预演已过期，禁止转入签批。' : screen.handoffReason ||
    (run.stale_simulation !== false || run.status !== 'READY' ? '预演状态尚未核实，暂不能签批。' : '');
  return `<div class="forecast-handoff"><button type="button" data-what-if-approval
    ${reason ? 'disabled aria-describedby="what-if-fence"' : ''}>核验无误 · 打开 Ring-0 带外签批</button>
    ${reason ? `<span id="what-if-fence">${escapeHtml(reason)}</span>` : ''}</div>`;
}

export function renderWhatIf(screen: WhatIfScreen): string {
  const run = screen.run;
  const error = screen.error ? `<p class="feedback" role="alert">${escapeHtml(screen.error)}</p>` : '';
  return `${forecastWarning(run)}${forecastSelectors(screen)}${error}
    ${run ? `<header class="forecast-summary"><strong>${escapeHtml(run.plant_namespace)}</strong>
      <small>计划 <code>${escapeHtml(run.plan_id ?? '—')}</code> · 快照 <code>${escapeHtml(run.snapshot_id)}</code></small></header>
      ${forecastHandoff(run, screen)}${renderWhatIfMetrics(run)}${renderWhatIfPlayback(run, screen)}${renderWhatIfCauses(run)}` : ''}`;
}
