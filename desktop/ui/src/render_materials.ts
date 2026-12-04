import { escapeHtml } from './markdown.ts';
import type { PlanningSnapshot } from './types.ts';

function dayClock(day: number, clock: string): string {
  if (day <= 0) return clock;
  return day === 1 ? `次日 ${clock}` : `第 ${day + 1} 天 ${clock}`;
}

function materialClock(shift: PlanningSnapshot, offset: number): string {
  const origin = Date.parse(shift.shift_started_at ?? '');
  if (Number.isFinite(origin) && shift.timezone) {
    const format = new Intl.DateTimeFormat('en-GB', { timeZone: shift.timezone, hourCycle: 'h23',
      year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' });
    const parts = Object.fromEntries(format.formatToParts(origin + offset * 1000).map(({ type, value }) => [type, value]));
    const date = `${parts.year}-${parts.month}-${parts.day}`;
    const day = (Date.parse(date) - Date.parse(shift.date || shift.shift_started_at?.slice(0, 10) || date)) / 86400000;
    return dayClock(day, `${parts.hour}:${parts.minute}:${parts.second}`);
  }
  const time = (shift.shift_start || '').trim().match(/^T?(\d{2})(?::?(\d{2})(?::?(\d{2}))?)?(?:[.,]0+)?$/);
  if (!time) return `开班后 ${offset} 秒`;
  const [, hours, minutes = '00', seconds = '00'] = time;
  const total = Number(hours) * 3600 + Number(minutes) * 60 + Number(seconds) + offset;
  const day = Math.floor(total / 86400);
  const secondOfDay = total % 86400;
  const clock = [Math.floor(secondOfDay / 3600), Math.floor(secondOfDay / 60) % 60, secondOfDay % 60]
    .map((part) => String(part).padStart(2, '0')).join(':');
  return dayClock(day, clock);
}

function renderMaterialShortages(shift: PlanningSnapshot): string {
  const { material_shortages } = shift;
  if (!material_shortages) return '';
  const entries = material_shortages.map(({ item, shortage_qty, orders, latest_consume_s, next_supply }) => {
    const deadline = materialClock(shift, latest_consume_s);
    const affected = orders.map((order) => order.trim()).join('、');
    const shortage = `${item.trim()} · 缺口 ${shortage_qty} · 影响订单 ${affected} · 最迟消耗 ${deadline}`;
    const arrival = next_supply ? `<br>${escapeHtml([
      `下一批 ${next_supply.id.trim()}`, `可用时间 ${next_supply.available_at?.trim() || materialClock(shift, next_supply.available_s)}`,
      `数量 ${next_supply.quantity}`, `来源单据 ${next_supply.source_doc?.trim() || '—'}`,
    ].join(' · '))}` : '';
    return `<li>${escapeHtml(shortage)}${arrival}</li>`;
  });
  return `<h3>缺件诊断</h3>${entries.length
    ? `<ul class="alerts">${entries.join('')}</ul>` : '<p class="empty">未发现物料短缺。</p>'}`;
}

export function renderMaterials(
  shift: PlanningSnapshot, renderTable: (columns: string[], rows: unknown[][], message: string) => string,
): string {
  const rows = shift.materials?.supplies.map(({ id, item, quantity, available_at, available_s, source_doc }) =>
    [id.trim(), item.trim(), quantity, available_at?.trim() || materialClock(shift, available_s), source_doc?.trim() || '—']);
  const supplies = rows ? `<h3>物料到货批次</h3>
    ${renderTable(['批次', '物料', '数量', '可用时间', '来源单据'], rows, '暂无物料到货批次。')}` : '';
  return supplies + renderMaterialShortages(shift);
}
