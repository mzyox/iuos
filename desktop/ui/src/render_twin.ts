import { escapeHtml } from './markdown.ts';
import { renderWhatIf } from './render_what_if.ts';
import { icons } from './icons.ts';
import { renderTwinTopology, renderTwinBuffer } from './twin_topology.ts';
import type { TwinScreen, TwinState, TwinUnit, TwinAssembly, TwinGap, TwinTimeline } from './twin_types.ts';

function twinEvidence(unit?: TwinUnit): string {
  if (unit?.evidence_kind === 'confirmed') return '<span class="tag good">已确认实绩 · confirmed</span>';
  if (unit?.evidence_kind === 'logical_projection') return '<span class="tag warn">逻辑推演 · logical_projection</span>';
  return '<span class="tag">位置来源未知</span>';
}

function twinStations(state: TwinState): string {
  const telemetry = new Map((state.telemetry ?? []).map((item) => [item.resource_id, item]));
  const positioned = new Map<string, TwinUnit[]>();
  for (const unit of state.units ?? []) {
    const p = unit.current_position;
    if (p?.kind !== 'station') continue;
    const group = positioned.get(p.ref_id) ?? [];
    group.push(unit); positioned.set(p.ref_id, group);
  }
  return (state.resources ?? []).map((resource) => {
    const id = resource.resource_id, sample = telemetry.get(id), temp = sample?.metrics?.temperature_c ?? sample?.metrics?.spindle_temp_c;
    const reading = sample?.clock_anomaly ? '采样时钟超前 · 时间异常' :
      sample?.telemetry_stale ? '遥测过期 · 上次读数' : !sample ? '缺少遥测' : '设备遥测';
    const dated = sample?.observed_at ? `<small>采样时间 <time>${escapeHtml(sample.observed_at)}</time></small>` : '';
    const units = (positioned.get(id) ?? []).map((u) => `<li><code>${escapeHtml(u.unit_id)}</code> ${twinEvidence(u)}</li>`).join('');
    return `<article class="card"><div class="card-heading"><h3>${escapeHtml(id)}</h3>
      <span class="tag ${sample && !sample.telemetry_stale && !sample.clock_anomaly ? '' : 'warn'}">${reading}</span></div>
      <p>${escapeHtml(resource.layout?.zone ?? resource.role ?? '—')} · ${escapeHtml(sample?.state ?? '状态未知')}
      · ${Number.isFinite(temp) ? escapeHtml(temp) + ' °C' : '温度未上报'}</p>${dated}
      ${units ? `<ul aria-label="工位上的单件">${units}</ul>` : '<small>无单件位置记录</small>'}</article>`;
  }).join('');
}

function twinUnitRow(unit: TwinUnit): string {
  const p = unit.current_position;
  const place = p ? [p.ref_id, p.lane_id, p.position_index == null ? null : '#' + p.position_index].filter(Boolean).join(' / ') : '位置未记录';
  return `<tr><th scope="row">${escapeHtml(unit.unit_id)}</th><td>${escapeHtml(place)}</td>
    <td>${twinEvidence(unit)}</td><td>${escapeHtml(unit.position_revision ?? '—')}</td></tr>`;
}

function twinAssembly(assembly: TwinAssembly): string {
  const slots = (assembly.slots ?? []).map((slot) => `<li>${escapeHtml(slot.slot_id)} ·
    ${escapeHtml((slot.bound_unit_ids ?? []).join('、') || '未绑定')} <small>/ 需 ${escapeHtml(slot.quantity)}</small></li>`).join('');
  const badge = assembly.kitting_ready === true ? '<span class="tag good">齐套就绪</span>' :
    assembly.kitting_ready === false ? '<span class="tag warn">尚未齐套</span>' : '<span class="tag">齐套状态未知</span>';
  return `<article class="card"><div class="card-heading"><h3>${escapeHtml(assembly.parent_unit_id)}</h3>${badge}</div>
    <p>${escapeHtml(assembly.operation_id)}</p><ul>${slots}</ul></article>`;
}

function twinPage<T>(items: T[], page: number, group: string) {
  const size = 30, count = Math.ceil(items.length / size), index = Math.max(0, Math.min(count - 1, page));
  const button = (label: string, next: number) => `<button type="button" data-twin-page="${escapeHtml(group)}" data-index="${escapeHtml(next)}"
    ${next < 0 || next >= count ? 'disabled' : ''}>${label}</button>`;
  const nav = count > 1 ? `<nav class="twin-pagination" aria-label="${escapeHtml(group)} 分页">${button('上一页', index - 1)}
    <span>${escapeHtml(index + 1)} / ${escapeHtml(count)}</span>${button('下一页', index + 1)}</nav>` : '';
  return { rows: items.slice(index * size, (index + 1) * size), nav };
}

function twinFacts(screen: TwinScreen, state: TwinState): string {
  const units = twinPage(state.units ?? [], screen.unitPage ?? 0, 'units');
  const assemblies = twinPage(state.assemblies ?? [], screen.assemblyPage ?? 0, 'assemblies');
  const lookup = new Map((state.units ?? []).map((u) => [u.unit_id, u]));
  const section = (title: string, body: string, className = 'twin-cards') => `<section class="twin-section"><h3>${title}</h3>
    <div class="${className}">${body || '<p class="empty">暂无记录。</p>'}</div></section>`;
  const table = units.rows.length ? `<div class="table-scroll"><table><thead><tr><th>单件</th><th>当前位置</th><th>证据</th>
    <th>位置版本</th></tr></thead><tbody>${units.rows.map(twinUnitRow).join('')}</tbody></table></div>${units.nav}` : '';
  return section('产线拓扑', renderTwinTopology(state), 'twin-map') + section('工位监测', twinStations(state)) +
    section('缓冲区', (state.buffers ?? []).map((b) => renderTwinBuffer(b, (id) => twinEvidence(lookup.get(id)))).join('')) +
    section('单件位置', table, 'twin-units') + section('合装齐套', assemblies.rows.map(twinAssembly).join('') + assemblies.nav);
}

function twinGaps(gaps: TwinGap[], active: boolean): string {
  if (!gaps?.length) return '';
  return `<div class="twin-gap" ${active ? 'role="alert"' : ''}><strong>${active ? '当前时点存在数据缺口' : '历史数据缺口'}</strong>
    <ul>${gaps.map((g) => `<li>${escapeHtml(g.stream_id)} · 序号 ${escapeHtml(g.from_sequence_no)}–${escapeHtml(g.to_sequence_no)}
      <br>${escapeHtml(g.start_at)} — ${escapeHtml(g.end_at)}<br>恢复快照 <code>${escapeHtml(g.snapshot_id)}</code></li>`).join('')}</ul></div>`;
}

function twinScrubber(timeline: TwinTimeline, screen: TwinScreen): string {
  const at = screen.at;
  if (!timeline.start_at || !timeline.end_at) return '<p class="empty">账本中尚无可回放的时间区间。</p>';
  const seconds = (iso: string) => Math.floor(Date.parse(iso) / 1000);
  const seek = (time: string, label: string) => `<button type="button" data-twin-seek="${escapeHtml(time)}"
    title="${escapeHtml(time)}">${escapeHtml(label)}</button>`;
  const anchors = timeline.anchors.map((a) => seek(a.at, (a.summary || a.kind) + ' · ' + a.at)).join('');
  const keyframes = timeline.keyframes.map((f) => seek(f.at, f.at)).join('');
  return `<section class="twin-timeline"><label for="twin-time">回放时间 <output id="twin-selected" for="twin-time">${escapeHtml(at ?? timeline.end_at)}</output></label>
    <input id="twin-time" type="range" step="1" min="${escapeHtml(seconds(timeline.start_at))}" max="${escapeHtml(seconds(timeline.end_at))}"
      value="${escapeHtml(seconds(at ?? timeline.end_at))}" aria-label="整秒时间轴">
    <div class="twin-boundaries"><time>${escapeHtml(timeline.start_at)}</time><time>${escapeHtml(timeline.end_at)}</time></div>
    <div class="twin-anchors"><button type="button" data-twin-play aria-pressed="${Boolean(screen.playing)}">${screen.playing ? '暂停' : '播放'}</button>
      ${[1, 5, 20].map((n) => `<button type="button" data-twin-speed="${n}" aria-pressed="${n === (screen.speed ?? 1)}">${n}x</button>`).join('')}</div>
    <div class="twin-anchors"><strong>异常锚点</strong>${anchors || '<small>暂无异常记录</small>'}</div>
    <details data-detail="twin-frames"><summary>关键帧 · ${escapeHtml(timeline.keyframes.length)}</summary><div class="twin-anchors">${keyframes}</div></details>
    ${timeline.data_gaps.length ? `<details data-detail="twin-gaps"><summary class="warn">历史数据缺口 · ${escapeHtml(timeline.data_gaps.length)}</summary>
      ${twinGaps(timeline.data_gaps, false)}</details>` : ''}</section>`;
}

export function renderTwin(screen: TwinScreen): string {
  const { mode, frame, timeline } = screen;
  const display = frame?.mode === mode ? frame : undefined, state = display?.state;
  const toolbar = `<div class="twin-toolbar"><nav aria-label="孪生模式"><button type="button" data-twin-mode="live" aria-pressed="${mode === 'live'}">实时监控 (Live)</button>
    <button type="button" data-twin-mode="replay" aria-pressed="${mode === 'replay'}">历史回放 (Replay)</button>
    <button type="button" data-twin-mode="what_if" aria-pressed="${mode === 'what_if'}">排程预演 (What-If)</button></nav>
    ${mode === 'replay' ? `<span class="twin-lock">${icons.lock}历史只读回放 · 禁止现场写入</span>` : ''}</div>`;
  if (mode === 'what_if') return toolbar + (screen.whatIf ? renderWhatIf(screen.whatIf) : '');
  return `${toolbar}${mode === 'replay' && timeline ? twinScrubber(timeline, screen) : ''}
    ${screen.error ? `<p class="feedback" role="alert">${escapeHtml(screen.error)}</p>` : ''}
    ${display && state ? `<header class="twin-meta"><strong>${escapeHtml(state.plant_namespace)}</strong><time>${escapeHtml(display.at)}</time>
      ${display.state_sha256 ? `<details data-detail="twin-digest"><summary>状态摘要 · SHA-256</summary><code>${escapeHtml(display.state_sha256)}</code></details>` : ''}</header>
      ${twinGaps(display.active_gaps, true)}${twinFacts(screen, state)}` : (!screen.error && (mode === 'live' || !timeline || timeline.end_at)) ?
      '<p class="empty" role="status">正在读取孪生状态…</p>' : ''}`;
}

