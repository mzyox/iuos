import { escapeHtml } from './markdown.ts';
import type { WhatIfCauses, WhatIfDirection, WhatIfRun } from './what_if_types.ts';

interface ForecastMetric {
  key: string; name: string; label: string; unit?: string; parts?: [string, string, string][];
}
const forecastMetrics: ForecastMetric[] = [
  { key: 'makespan_s', name: 'Makespan', label: '总完工跨度', unit: 's' },
  { key: 'throughput_units', name: 'Throughput', label: '班次完工产量', unit: '件' },
  { key: 'tardiness_s', name: 'Tardiness', label: '订单总拖期', unit: 's' },
  { key: 'utilization', name: 'Utilization', label: '设备有效利用率', unit: '%' },
  { key: 'blocking_time_s', name: 'Blocking Time', label: '缓冲堵线时长', unit: 's' },
  { key: 'starvation_time_s', name: 'Starvation Time', label: '工位饥饿时长', unit: 's' },
  { key: 'setup_time_s', name: 'Setup Time', label: '换型损失', unit: 's' },
  { key: 'buffer_peak', name: 'Buffer Peak', label: '缓冲峰值', parts: [
    ['peak_occupancy', '占用', '件'], ['peak_utilization', '占用率', '%']] },
  { key: 'material_shortage', name: 'Material Shortage', label: '缺料', parts: [
    ['shortage_wait_s', '等待', 's'], ['unmet_count', '未满足', '项']] },
  { key: 'wip', name: 'WIP', label: '在制品', parts: [
    ['average_units', '平均', '件'], ['peak_units', '峰值', '件']] },
];

const forecastNumber = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 3 });
function forecastValue(value: number | undefined, unit: string, delta: boolean): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  const number = forecastNumber.format(unit === '%' ? value * 100 : value);
  const suffix = unit === '%' ? (delta ? ' pp' : '%') : ' ' + unit;
  return (delta && value > 0 ? '+' : '') + number + suffix;
}

function forecastDirection(direction?: WhatIfDirection): string {
  const labels = { improved: '改善', worsened: '恶化', unchanged: '持平', indeterminate: '待定' };
  const key = direction && Object.hasOwn(labels, direction) ? direction : 'indeterminate';
  return `<span class="tag forecast-${key}">${labels[key]} · ${key}</span>`;
}

function forecastMetricRow(run: WhatIfRun, metric: ForecastMetric): string {
  const values = (['baseline', 'candidate', 'delta'] as const).map(track => {
    const value = run.metrics[track][metric.key];
    const body = metric.parts ? metric.parts.map(([key, label, unit]) =>
      `<span><small>${label}</small> ${forecastValue(typeof value === 'object' ? value[key] : undefined, unit, track === 'delta')}</span>`
    ).join('') : forecastValue(typeof value === 'number' ? value : undefined, metric.unit!, track === 'delta');
    return `<td>${body}</td>`;
  }).join('');
  const direction = run.improvement_direction[metric.key];
  const badges = metric.parts ? metric.parts.map(([key, label]) =>
    `<span><small>${label}</small> ${forecastDirection(typeof direction === 'object' ? direction[key] : direction)}</span>`
  ).join('') : forecastDirection(typeof direction === 'string' ? direction : undefined);
  return `<tr data-metric="${metric.key}"><th scope="row">${metric.label}<small>${metric.name}</small></th>
    ${values}<td>${badges}</td></tr>`;
}

export function renderWhatIfMetrics(run: WhatIfRun): string {
  return `<section class="twin-section forecast-metrics"><h3>十维指标对比</h3><div class="table-scroll"><table>
    <thead><tr><th scope="col">指标</th><th scope="col">原计划 (Baseline)</th><th scope="col">候选计划 (Candidate)</th>
    <th scope="col">差值 (Delta)</th><th scope="col">优化方向</th></tr></thead><tbody>
    ${forecastMetrics.map(metric => forecastMetricRow(run, metric)).join('')}</tbody></table></div></section>`;
}

const forecastReasons: Record<string, string> = {
  upstream_wait: '等待上游', soak_wait: '等待静置', marriage_wait: '等待齐套', material_wait: '等待物料',
};
const causeLabels: Record<keyof WhatIfCauses, string> = {
  blocking_by_buffer: '缓冲区堵线', starvation_by_reason: '工位饥饿原因',
  unmet_materials: '未满足物料', tardy_orders: '拖期订单', sequence_violations: '混流序列违约',
};

function forecastCauseList(causes: WhatIfCauses, key: keyof WhatIfCauses): string {
  const data = causes[key];
  if (!Array.isArray(data)) return Object.entries(data).map(([cause, seconds]) => {
    const reason = key === 'starvation_by_reason' && Object.hasOwn(forecastReasons, cause) ? forecastReasons[cause] + ' · ' : '';
    return `<li>${reason}<code>${escapeHtml(cause)}</code> · ${escapeHtml(seconds)} s</li>`;
  }).join('');
  return data.map(row => {
    if (key === 'unmet_materials') return `<li><b>${escapeHtml(row.item_id)}</b> · 缺 ${escapeHtml(row.shortage_quantity)}
      ${escapeHtml(row.stock_uom)}<small>${[row.order_id, row.operation_id, row.unit_id].filter(Boolean).map(escapeHtml).join(' / ')}</small></li>`;
    if (key === 'tardy_orders') return `<li><b>${escapeHtml(row.order_id)}</b> · ${escapeHtml(row.tardiness_s)} s
      <small>加权拖期 ${escapeHtml(row.weighted_tardiness_s)} s</small></li>`;
    const rule = [row.rule, row.resource_id, row.option, row.value].filter(v => v != null).map(escapeHtml).join(' · ');
    return `<li>${rule}<small>${Array.isArray(row.unit_ids) ? row.unit_ids.map(escapeHtml).join('、') : ''}</small></li>`;
  }).join('');
}

export function renderWhatIfCauses(run: WhatIfRun): string {
  const cards = (Object.keys(causeLabels) as (keyof WhatIfCauses)[]).map(key => {
    const lists = (['baseline', 'candidate'] as const).map(track => {
      const rows = forecastCauseList(run.bottlenecks[track], key);
      return `<div><h5>${track === 'baseline' ? 'Baseline' : 'Candidate'}</h5>
        ${rows ? `<ul>${rows}</ul>` : '<small>无</small>'}</div>`;
    }).join('');
    return `<article class="card"><h4>${causeLabels[key]}</h4>${lists}</article>`;
  }).join('');
  return `<section class="twin-section forecast-causes"><h3>瓶颈根因</h3><div class="twin-cards">${cards}</div></section>`;
}
