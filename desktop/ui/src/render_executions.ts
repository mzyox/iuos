import { escapeHtml } from './markdown.ts';
import type { PlantState } from './types.ts';

const executionStates: Record<string, string> = { scheduled: '待开工', running: '执行中', completed: '已完工' };

function executionTime(actual?: string, planned?: string, timeZone?: string): string {
  const value = actual || planned;
  if (!value) return '—';
  const stamp = new Date(value);
  const clock = Number.isNaN(stamp.getTime()) ? value : stamp.toLocaleString('zh-CN', { timeZone });
  return `${actual ? '实绩' : '计划'} ${clock}`;
}

export function renderExecutions(state: PlantState): string {
  const rows = Object.values(state.executions);
  const counts: Record<string, number> = { scheduled: 0, running: 0, completed: 0 };
  const zone = state.planning?.timezone;
  const body = rows.map((row) => {
    if (Object.hasOwn(counts, row.state)) counts[row.state]++;
    const fields = [row.order_id, row.operation_id, row.unit_id || '—', row.resource_id || '—',
      Object.hasOwn(executionStates, row.state) ? executionStates[row.state] : row.state, row.completed_quantity,
      executionTime(row.actual_starts_at, row.starts_at, zone), executionTime(row.actual_ends_at, row.ends_at, zone)];
    return `<tr>${fields.map((value) => `<td>${escapeHtml(value)}</td>`).join('')}</tr>`;
  }).join('');
  const columns = ['订单', '工序', '单件 / 批次', '资源', '状态', '已完成', '开始时间', '结束时间'];
  return `<h3>MES 生产执行</h3><div class="tag-list">
    <span class="pill">已排程 ${counts.scheduled}</span><span class="pill warn">执行中 ${counts.running}</span>
    <span class="pill good">已完工 ${counts.completed}</span></div>
    <p>在 ERPNext 工作台打开 IUOS Dispatch Execution，登记开工、完工和实绩数量。</p>
    ${body ? `<div class="table-scroll"><table><thead><tr>${columns.map((column) => `<th scope="col">${column}</th>`).join('')}</tr>
    </thead><tbody>${body}</tbody></table></div>` : '<p class="empty">暂无已下发执行记录。</p>'}`;
}
