import { escapeHtml } from './markdown.ts';
import { renderTwinBuffer, renderTwinTopology } from './twin_topology.ts';
import type { WhatIfFrame, WhatIfRun, WhatIfScreen, WhatIfTrack, WhatIfTrackName } from './what_if_types.ts';

const forecastTrackNames = { baseline: '原计划 (Baseline)', candidate: '候选计划 (Candidate)' };
const forecastStates: Record<string, string> = {
  running: '运行中', setup: '换型中', blocked: '堵线', starved: '饥饿', down: '停机', idle: '空闲',
};
function forecastEvidence(kind?: string): string {
  return kind === 'simulated' ? '<span class="tag forecast-evidence">模拟推演 · simulated</span>' :
    '<span class="tag warn">位置来源未知</span>';
}

function forecastStations(track: WhatIfTrack): string {
  const cards = track.stations.map(station => {
    const state = Object.hasOwn(forecastStates, station.state) ? station.state : 'unknown';
    const units = station.occupants.map(u =>
      `<li><code>${escapeHtml(u.unit_id)}</code> · ${escapeHtml(u.operation_id)} ${forecastEvidence(station.evidence_kind)}</li>`
    ).join('');
    return `<li><strong>${escapeHtml(station.resource_id)}</strong>
      <span class="tag forecast-station-${state}">${forecastStates[state] ?? '未知'} · <code>${escapeHtml(state)}</code></span>
      ${station.reason ? `<small>${escapeHtml(station.reason)}</small>` : ''}${units ? `<ul>${units}</ul>` : ''}</li>`;
  }).join('');
  return cards ? `<ul class="forecast-stations">${cards}</ul>` : '<p class="empty">暂无工位。</p>';
}

function forecastUnits(track: WhatIfTrack): string {
  if (!track.units.length) return '<p class="empty">暂无单件。</p>';
  const rows = track.units.map(unit => {
    const position = unit.current_position;
    const ids = position?.resource_ids?.join('、') || position?.ref_id;
    const place = position ? [ids, position.lane_id, position.position_index != null ? '#' + position.position_index : '']
      .filter(Boolean).map(escapeHtml).join(' / ') : unit.route_complete ? '工艺路线已完成' : '位置未记录';
    return `<tr><th scope="row">${escapeHtml(unit.unit_id)}</th><td>${place}</td>
      <td>${forecastEvidence(position ? position.evidence_kind : unit.evidence_kind)}</td></tr>`;
  }).join('');
  return `<div class="table-scroll"><table><thead><tr><th>单件</th><th>模拟位置</th><th>证据</th></tr></thead>
    <tbody>${rows}</tbody></table></div>`;
}

function forecastTrack(frame: WhatIfFrame, name: WhatIfTrackName): string {
  const track = frame[name];
  if (track?.mode !== 'what_if' || track.evidence_kind !== 'simulated') return '<p class="feedback">轨道缺少模拟证据。</p>';
  const resources = track.stations.map(station => ({ resource_id: station.resource_id,
    layout: { ...station.layout, zone: [station.layout?.zone, station.state].filter(Boolean).join(' · ') } }));
  const buffers = track.buffers.map(buffer => renderTwinBuffer(buffer, () => forecastEvidence(buffer.evidence_kind))).join('');
  return `<article class="forecast-track"><header><h3>${forecastTrackNames[name]}</h3>${forecastEvidence(track.evidence_kind)}</header>
    ${renderTwinTopology({ resources, buffers: track.buffers }, 'forecast-arrow-' + name)}
    <h4>工位状态</h4>${forecastStations(track)}
    <h4>缓冲区车道</h4><div class="forecast-buffers">${buffers || '<small>暂无缓冲区。</small>'}</div>
    <details data-detail="forecast-${name}-units"><summary>单件位置 · ${escapeHtml(track.units.length)}</summary>
    ${forecastUnits(track)}</details></article>`;
}

function forecastTimeline(run: WhatIfRun, screen: WhatIfScreen): string {
  const speeds = [1, 10, 60].map(speed => `<button type="button" data-what-if-speed="${speed}"
    aria-pressed="${screen.speed === speed}">${speed}x</button>`).join('');
  const anchors = (['baseline', 'candidate'] as const).map(track => {
    const jumps = run.timeline.anchors[track].map(a =>
      `<button type="button" data-what-if-offset="${escapeHtml(a.offset_s)}">${escapeHtml(a.kind)} · +${escapeHtml(a.offset_s)} s</button>`
    ).join('');
    return jumps ? `<div class="twin-anchors"><strong>${forecastTrackNames[track]}</strong>${jumps}</div>` : '';
  }).join('');
  return `<section class="twin-timeline"><label for="what-if-offset">双轨同步时间轴
    <output id="what-if-selected" for="what-if-offset">${escapeHtml(screen.offset)} s</output></label>
    <input id="what-if-offset" type="range" min="0" max="${escapeHtml(run.timeline.end_s)}" step="1" value="${escapeHtml(screen.offset)}">
    <div class="twin-boundaries"><span>0 s</span><span>${escapeHtml(run.timeline.end_s)} s</span></div>
    <div class="forecast-transport"><button type="button" data-what-if-play aria-pressed="${screen.playing}" ${run.timeline.end_s === 0 ? 'disabled' : ''}>
      ${screen.playing ? '暂停' : '播放'}</button><span>倍速</span>${speeds}</div>
    ${anchors ? `<details data-detail="forecast-anchors"><summary>关键事件锚点</summary>${anchors}</details>` : ''}</section>`;
}

export function renderWhatIfPlayback(run: WhatIfRun, screen: WhatIfScreen): string {
  const frame = screen.frame;
  const current = frame?.mode === 'what_if' && frame.evidence_kind === 'simulated' && frame.run_id === run.run_id &&
    frame.snapshot_id === run.snapshot_id && frame.offset_s === screen.offset;
  return `<section class="twin-section"><h3>双轨产线预演</h3>${forecastTimeline(run, screen)}
    ${current ? `<div class="forecast-tracks">${forecastTrack(frame, 'baseline')}${forecastTrack(frame, 'candidate')}</div>` :
      '<p class="empty">等待当前时点的模拟帧。</p>'}</section>`;
}
