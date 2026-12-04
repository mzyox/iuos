import { escapeHtml } from './markdown.ts';
import type { TwinBuffer, TwinLayout, TwinState } from './twin_types.ts';

interface TopologyNode {
  id: string; zone: string; kind: string; stage: number; lane: number;
  upstream: string[]; downstream: string[]; x: number; y: number;
}

type TwinMapState = Pick<TwinState, 'resources' | 'buffers'>;

function twinNodes(state: TwinMapState): TopologyNode[] {
  const nodes: TopologyNode[] = [];
  const ranks = new Map<string, number>();
  for (const resource of state.resources ?? []) {
    const layout: TwinLayout = resource.layout ?? {};
    const stage = Number.isFinite(layout.stage_order) ? Number(layout.stage_order) : 0;
    ranks.set(resource.resource_id, stage);
    nodes.push({ id: resource.resource_id, zone: layout.zone ?? resource.role ?? '工位', kind: 'station', stage,
      lane: Number(layout.lane_index) || 0, upstream: layout.upstream_ids ?? [], downstream: layout.downstream_ids ?? [], x: 0, y: 0 });
  }
  for (const buffer of state.buffers ?? []) {
    const neighbors = (ids: string[]) => ids.filter((id) => ranks.has(id)).map((id) => ranks.get(id)!);
    const upstream = neighbors(buffer.upstream_ids ?? []), downstream = neighbors(buffer.downstream_ids ?? []);
    const before = upstream.length ? Math.max(...upstream) : Math.min(...downstream) - 1;
    const after = downstream.length ? Math.min(...downstream) : before + 1;
    nodes.push({ id: buffer.buffer_id, zone: buffer.kind ?? '缓冲区', kind: 'buffer', stage: Number.isFinite(before) ? (before + after) / 2 : 0,
      lane: 0, upstream: buffer.upstream_ids ?? [], downstream: buffer.downstream_ids ?? [], x: 0, y: 0 });
  }
  const columns = [...new Set(nodes.map((node) => node.stage))].sort((a, b) => a - b);
  columns.forEach((stage, column) => {
    const peers = nodes.filter((node) => node.stage === stage).sort((a, b) => a.lane - b.lane || a.id.localeCompare(b.id));
    peers.forEach((node, row) => { node.x = 18 + column * 182; node.y = 14 + row * 70; });
  });
  return nodes;
}

function twinEdges(nodes: TopologyNode[], marker: string): string {
  const index = new Map(nodes.map((node) => [node.id, node])), seen = new Set<string>();
  const paths: string[] = [];
  function edge(from: string, to: string) {
    const a = index.get(from), b = index.get(to), key = JSON.stringify([from, to]);
    if (!a || !b || seen.has(key)) return;
    seen.add(key);
    const start = a.x + 128, end = b.x - 4, y1 = a.y + 22, y2 = b.y + 22, middle = (start + end) / 2;
    const path = a.x < b.x ? `M${start} ${y1} C${middle} ${y1} ${middle} ${y2} ${end} ${y2}`
      : `M${start} ${y1} Q${start + 18} ${y1} ${start + 12} ${a.y + 52} L${end - 9} ${b.y + 52} Q${end - 16} ${y2} ${end} ${y2}`;
    paths.push(`<path data-from="${escapeHtml(from)}" data-to="${escapeHtml(to)}" d="${escapeHtml(path)}" marker-end="url(#${marker})"><title>${escapeHtml(from)} → ${escapeHtml(to)}</title></path>`);
  }
  for (const node of nodes) {
    for (const id of node.upstream) edge(id, node.id);
    for (const id of node.downstream) edge(node.id, id);
  }
  return paths.join('');
}

export function renderTwinTopology(state: TwinMapState, markerId = 'twin-arrow'): string {
  const nodes = twinNodes(state);
  const marker = escapeHtml(markerId);
  if (!nodes.length) return '<p class="empty">尚无拓扑节点。</p>';
  const width = Math.max(...nodes.map((n) => n.x)) + 158, height = Math.max(...nodes.map((n) => n.y)) + 62;
  const labels = nodes.map((n) => `<g class="twin-node ${n.kind}" transform="translate(${escapeHtml(n.x)} ${escapeHtml(n.y)})">
    <title>${escapeHtml(n.id)} · ${escapeHtml(n.zone)}</title><rect width="128" height="44" rx="8"/>
    <text x="10" y="18">${escapeHtml(n.id.length > 16 ? n.id.slice(0, 15) + '…' : n.id)}</text>
    <text class="zone" x="10" y="34">${escapeHtml(n.zone.length > 16 ? n.zone.slice(0, 15) + '…' : n.zone)}</text></g>`).join('');
  return `<div class="twin-canvas" tabindex="0" aria-label="可滚动的产线拓扑"><svg width="${escapeHtml(width)}" height="${escapeHtml(height)}"
    viewBox="0 0 ${escapeHtml(width)} ${escapeHtml(height)}" role="img" aria-label="工位与缓冲区有向拓扑">
    <defs><marker id="${marker}" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto">
    <path d="M0 0L8 4L0 8Z"/></marker></defs><g class="twin-edges">${twinEdges(nodes, marker)}</g>${labels}</svg></div>`;
}

export function renderTwinBuffer(buffer: TwinBuffer, evidence: (id: string) => string): string {
  const assigned = new Set<string>();
  const lanes = (buffer.lanes ?? []).map((lane) => {
    const slots = [...(lane.units ?? [])].sort((a, b) => a.position_index - b.position_index);
    for (const slot of slots) assigned.add(slot.unit_id);
    const items = slots.map((unit) => `<li><small>#${escapeHtml(unit.position_index)}</small>
      <code>${escapeHtml(unit.unit_id)}</code>${evidence(unit.unit_id)}${unit.entered_at ? `<small>${escapeHtml(unit.entered_at)}</small>` : ''}</li>`).join('');
    return `<div class="twin-lane"><strong>${escapeHtml(lane.lane_id)}</strong><small>${escapeHtml(slots.length)} / ${escapeHtml(lane.capacity)}</small>
      ${items ? `<ol>${items}</ol>` : '<span class="empty">空车道</span>'}</div>`;
  }).join('');
  const waiting = (buffer.occupants ?? []).filter((id) => !assigned.has(id)).map((id) =>
    `<li><code>${escapeHtml(id)}</code> ${evidence(id)}</li>`).join('');
  return `<article class="card"><h3>${escapeHtml(buffer.buffer_id)}</h3><p>${escapeHtml(buffer.kind)} · 容量 ${escapeHtml(buffer.capacity)}
    · 最短停留 ${escapeHtml(buffer.min_lag_s)} s</p>${lanes || '<p class="empty">暂无车道记录。</p>'}
    ${waiting ? `<p class="warn">槽位未确认</p><ul>${waiting}</ul>` : ''}</article>`;
}

