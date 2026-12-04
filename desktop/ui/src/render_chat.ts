import { icons } from './icons.ts';
import { escapeHtml, renderMarkdown } from './markdown.ts';
import { onlineCount, renderAudit, renderOperations, renderResources } from './render_cockpit.ts';
import { renderReports } from './render_reports.ts';
import type { AgentConfig, Catalog, ChatMessage, ChatSession, Health, InspectorTab, Json, PlantState, ToolStep, View } from './types.ts';

export const viewTitles: Record<View, string> = {
  workbench: '协同工作台', twin: '产线数字孪生', adapters: '接入层适配器', skills: '技能与工具库',
};
export const tabTitles: Record<InspectorTab, string> = {
  reasoning: '推理轨迹', resources: '6R 与遥测', operations: '产线作业', reports: '排程证据', audit: 'Ring-0 审计',
};
export function paintInspector(tab: InspectorTab, session: ChatSession | undefined, selected: string | undefined,
  plant: PlantState | null, health: Health | null, limit: number): void {
  for (const button of document.querySelectorAll('#inspector nav button')) button.setAttribute('aria-pressed', String(button.getAttribute('data-action') === tab));
  const messages = session?.messages ?? [];
  const message = messages.find((entry) => entry.id === selected) ?? messages.findLast((entry) => entry.role === 'assistant');
  paint('inspector-body', tab === 'reasoning' ? renderReasoning(message) : tab === 'audit' ?
    renderAudit(plant?.recent_audit ?? [], health?.ring0_chain_valid) : !plant ? '<p class="empty">尚未读取厂区状态。</p>' :
      tab === 'resources' ? renderResources(plant, limit) : tab === 'reports' ? renderReports(plant) : renderOperations(plant));
}

export function bindShortcuts(chat: HTMLTextAreaElement, search: HTMLInputElement, overlay: HTMLElement, act: (action: string) => void): void {
  document.onkeydown = (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.target === chat && event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); chat.form?.requestSubmit(); return; }
    if (event.target === search && event.key === 'Enter') {
      event.preventDefault(); document.querySelector<HTMLButtonElement>('#command-results button')?.click(); return;
    }
    if (!overlay.hidden || document.querySelector('dialog[open]')) return;
    const key = event.key.toLowerCase();
    const action = event.ctrlKey && !event.altKey ? ({ b: 'sidebar', j: 'inspector', k: 'commands' } as Record<string, string>)[key] :
      event.altKey && !event.ctrlKey && key === 'n' ? 'new' : '';
    if (action) { event.preventDefault(); act(action); }
  };
}
const toolStatuses = { running: '运行中', completed: '已完成', error: '异常' };
const moduleIcons = { workbench: icons.messageSquare, twin: icons.network, adapters: icons.cable, skills: icons.puzzle };

export function applyIcon(uri: string, bootIcon: HTMLImageElement): void {
  if (!/^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}$/.test(uri)) return;
  bootIcon.src = uri;
  document.body.style.setProperty('--iuos-icon', `url("${uri}")`);
}

export function renderSidebar(
  catalog: Catalog | null, health: Health | null, sessions: ChatSession[], activeId: string | undefined, view: View,
): string {
  const online = onlineCount(health);
  const total = catalog?.adapters?.length ?? Object.keys(health?.adapters ?? {}).length;
  const badges: Partial<Record<View, string>> = {
    adapters: total ? `<span class="badge ${online === total ? 'good' : ''}">${online}/${total}</span>` : '',
    skills: catalog ? `<span class="badge">${catalog.tools.length + catalog.skills.length}</span>` : '',
  };
  const modules = Object.entries(viewTitles).map(([id, name]) => `<button type="button" class="nav-item"
    data-action="${escapeHtml(id)}" aria-current="${view === id ? 'page' : 'false'}">
    <span class="icon-label">${moduleIcons[id as View]}${escapeHtml(name)}</span>${badges[id as View] ?? ''}</button>`).join('');
  const records = sessions.map((session) => {
    const running = session.status === 'running';
    return `<li class="session-row ${view === 'workbench' && session.id === activeId ? 'active' : ''}">
      <button type="button" class="session-open" data-session="${escapeHtml(session.id)}"
        title="${escapeHtml(session.title)}" aria-current="${view === 'workbench' && session.id === activeId}">
        ${running ? '<span class="pulse" aria-label="运行中" title="运行中"></span>' : ''}
        <span>${escapeHtml(session.title)}</span></button>
      <button type="button" class="icon-button delete" data-delete="${escapeHtml(session.id)}"
        aria-label="删除会话：${escapeHtml(session.title)}" title="${running ? '会话运行中' : '删除会话'}"
        ${running ? 'disabled' : ''}>${icons.trash}</button>
    </li>`;
  }).join('');
  return `<button type="button" class="new-session" data-action="new">${icons.plus} 新建会话 <kbd>Alt+N</kbd></button>
    <nav class="module-nav" aria-label="架构模块"><h2>架构模块</h2>${modules}</nav>
    <section class="history" aria-labelledby="history-title"><h2 id="history-title">会话记录</h2>
      ${records ? `<ul>${records}</ul>` : '<p class="empty">暂无会话</p>'}</section>`;
}

export function renderModelStatus(config: AgentConfig | null): string {
  const configured = config?.has_api_key;
  return `<strong class="icon-label">${icons.settings}模型与端点设置</strong>
    <small><i class="dot ${configured ? 'good' : ''}" aria-hidden="true"></i>
    ${configured ? '已配置' : '未配置'}${config?.model ? ` · ${escapeHtml(config.model)}` : ''}</small>`;
}

function summarizeTools(steps: ToolStep[]) {
  return {
    running: steps.findIndex((step) => step.status === 'running'),
    errors: steps.filter((step) => step.status === 'error').length,
    ms: steps.reduce((total, step) => {
      const latency = step.latency_ms ?? 0;
      return total + (Number.isFinite(latency) ? latency : 0);
    }, 0),
  };
}

function activeToolStep(steps: ToolStep[], index: number): string {
  return `正在执行第 ${index + 1} 步 · <code>${escapeHtml(steps[index].name)}</code>...`;
}

function renderReasoningLink(messageId: string, steps: ToolStep[]): string {
  const { running, errors, ms } = summarizeTools(steps);
  const active = running >= 0;
  return `<button type="button" class="reasoning-link ${active ? 'is-live' : errors ? 'is-error' : 'is-complete'}" data-message="${escapeHtml(messageId)}">
    <span class="icon-label">${active ? icons.loader : errors ? icons.shieldAlert : icons.checkCircle}<span>${active
      ? activeToolStep(steps, running)
      : `已调用 ${steps.length} 个工业工具 · 耗时 <code>${ms} ms</code>${errors ? ` · ${errors} 步异常` : ''}`}</span></span>
    <span class="reasoning-cta">在右侧边栏查看推理轨迹 →</span></button>`;
}

function renderChatMessage(message: ChatMessage): string {
  if (message.role === 'user') return `<article class="user-message"><p>${escapeHtml(message.content)}</p></article>`;
  const steps = message.tool_steps ?? [];
  const latency = message.latency_ms == null ? '' : `<small>${escapeHtml((message.latency_ms / 1000).toFixed(1))}s</small>`;
  return `<article class="assistant-message">
    <header><span class="avatar brand-icon" aria-hidden="true"></span><strong>IUOS</strong>${latency}${message.streaming ?
      '<span class="pulse" aria-label="正在生成" title="正在生成"></span>' : ''}</header>
    ${steps.length ? renderReasoningLink(message.id, steps) : ''}
    ${message.thinking ? `<details class="thinking" data-detail="thinking-${escapeHtml(message.id)}"><summary>${icons.chevronRight}思考过程</summary>
      <div class="markdown">${renderMarkdown(message.thinking)}</div></details>` : ''}
    ${message.content ? `<div class="markdown">${renderMarkdown(message.content)}</div>` : message.streaming
      ? `<p class="streaming-status icon-label" role="status">${icons.loader}正在思考与查询现场数据…</p>` : ''}
    ${message.error ? `<p class="feedback">${escapeHtml(message.error)}</p>` : ''}
  </article>`;
}

export function renderWorkbench(session: ChatSession | undefined): string {
  if (session?.messages.length) {
    return `<div class="messages">${session.messages.map((message) => renderChatMessage(message)).join('')}</div>`;
  }
  return `<div class="home-hero">
    <div class="icon-pedestal"><span class="hero-icon brand-icon" aria-hidden="true"></span></div>
    <h2>IUOS 协同工作台</h2>
  </div>`;
}

export function updateComposerButtons(chat: HTMLTextAreaElement, running: boolean, sending: boolean, stopping: boolean): void {
  const send = document.getElementById('send') as HTMLButtonElement;
  const stop = document.getElementById('stop-chat') as HTMLButtonElement;
  const focused = document.activeElement;
  send.hidden = running;
  stop.hidden = !running;
  stop.setAttribute('aria-disabled', String(stopping));
  send.setAttribute('aria-disabled', String(sending));
  if (running && focused === send) stop.focus();
  if (!running && focused === stop) chat.focus();
}

function renderToolDetail(label: string, key: string, id: string, value: Json): string {
  let preview = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
  if (typeof value === 'string' && /^\s*[\[{]/.test(value)) {
    try { preview = JSON.stringify(JSON.parse(value), null, 2); } catch { /* Plain text or a truncated result. */ }
  }
  return `<details data-detail="${key}-${escapeHtml(id)}"><summary>${icons.chevronRight}${label}</summary>
    <pre><code>${escapeHtml(preview || '—')}</code></pre></details>`;
}

export function renderReasoning(message: ChatMessage | undefined): string {
  if (!message?.tool_steps?.length) return '<p class="empty">这条回复暂无工具调用记录。</p>';
  const steps = message.tool_steps;
  const { running, errors, ms } = summarizeTools(steps);
  const live = running >= 0 || message.streaming;
  const tone = { running: 'good', completed: 'good', error: 'bad' };
  const summary = `<div class="card reasoning-summary ${errors ? 'is-error' : live ? 'is-live' : 'is-complete'}">
    <div class="card-heading"><strong class="icon-label">${errors ? icons.shieldAlert : live ? icons.loader : icons.checkCircle}
      ${errors ? '工具调用异常' : live ? '工具调用进行中' : '工具调用已完成'}</strong><code>${ms} ms</code></div>
    <p>总计 <code>${steps.length}</code> 步${errors ? ` · ${errors} 步异常` : ''}
      ${running >= 0 ? ` · ${activeToolStep(steps, running)}` : message.streaming ? ' · 正在生成' : ''}</p>
  </div>`;
  return `${summary}<ol class="stack tool-steps">${steps.map((step, index) => `<li class="card tool-step">
    <div class="card-heading">
      <h3><span class="step-index">#${index + 1}</span><code>${escapeHtml(step.name)}</code></h3>
      <div class="step-meta"><span class="pill ${escapeHtml(tone[step.status] ?? '')}">${escapeHtml(toolStatuses[step.status] ?? step.status)}</span>
        ${step.latency_ms == null ? '' : `<small>${escapeHtml(step.latency_ms)} ms</small>`}</div></div>
    ${renderToolDetail('调用参数', 'args', step.call_id, step.arguments)}
    ${step.result_preview === undefined ? '' : renderToolDetail('结果预览', 'result', step.call_id, step.result_preview)}
  </li>`).join('')}</ol>`;
}

export function renderModelModal(config: AgentConfig | null): string {
  const protocols = ['openai-completions', 'anthropic-messages', 'openai-responses'];
  const sdk = !config ? '尚未读取模型配置。' : config.dsh_error || (!config.dsh_available ?
    '未检测到 DeepSeek Harness。请检查安装和 PATH。' : config.dsh_running ? 'DeepSeek Harness SDK 运行中' : '');
  return `<button type="button" class="icon-button close" data-action="close" aria-label="关闭模型设置">${icons.x}</button>
    <h2 id="model-title">模型与端点设置</h2>
    ${sdk ? `<p class="modal-note">${escapeHtml(sdk)}</p>` : ''}
    <form id="model-form" autocomplete="off">
      <label>提供商<select name="provider_mode">
        <option value="deepseek">DeepSeek 官方</option>
        <option value="custom"${config?.provider_mode === 'custom' ? ' selected' : ''}>自定义兼容接口</option>
      </select></label>
      <label>API 协议<select name="api">${protocols.map((api) =>
        `<option${config?.api === api ? ' selected' : ''}>${escapeHtml(api)}</option>`).join('')}</select></label>
      <label>端点地址<input type="url" name="base_url" required value="${escapeHtml(config?.base_url ?? 'https://api.deepseek.com')}"></label>
      <label>模型 ID<input name="model" required value="${escapeHtml(config?.model ?? 'deepseek-chat')}"></label>
      <label>API 密钥<input type="password" name="api_key" autocomplete="new-password"
        placeholder="${escapeHtml(config?.has_api_key ? config.api_key_masked : '输入 API 密钥')}"></label>
      ${config?.has_api_key ? '<label class="checkbox"><input type="checkbox" name="clear_api_key"> 清除密钥</label>' : ''}
      <p id="model-feedback" class="feedback" role="status"></p>
      <div class="decision-actions"><button type="submit" class="primary">保存设置</button></div>
    </form>`;
}

export function renderCommandPalette(query: string): string {
  const commands = [
    ['new', '新建会话', 'Alt+N'], ...Object.entries(viewTitles), ...Object.entries(tabTitles),
    ['model', '模型与端点设置'], ['theme', '切换深浅主题'], ['boot', '重播入场动画'], ['refresh', '刷新厂区状态'],
  ];
  const matching = commands.filter((row) => row.join(' ').toLowerCase().includes(query.trim().toLowerCase()));
  return matching.length ? `<ul class="stack command-list">${matching.map(([action, label, hint]) =>
    `<li><button type="button" data-action="${escapeHtml(action)}">${escapeHtml(label)}${hint ? `<kbd>${escapeHtml(hint)}</kbd>` : ''}</button></li>`).join('')}</ul>`
    : '<p class="empty">没有匹配的命令。</p>';
}

const rendered = new WeakMap<HTMLElement, string>();
export function paint(id: string, html: string, stickToBottom = false): void {
  const node = document.getElementById(id)!;
  if (rendered.get(node) === html) return;
  const focusable = 'button, summary, input[id], textarea[id], select[id]';
  const focusKey = (item: Element) => (item.id ? `id:${item.id}` : undefined) ??
    (item.matches('summary') ? item.closest('details')?.getAttribute('data-detail') : undefined) ??
    ['action', 'session', 'message', 'ticket', 'delete', 'execution', 'twin-mode', 'twin-seek', 'twin-page',
      'twin-play', 'twin-speed', 'what-if-play', 'what-if-speed', 'what-if-offset', 'what-if-approval'].map((key) => {
      const value = item.getAttribute(`data-${key}`);
      return value !== null ? `${key}:${value}` : '';
    }).find(Boolean);
  const focused = document.activeElement;
  const focus = focused?.matches(focusable) && node.contains(focused) ? focusKey(focused) : undefined;
  const selection = focused instanceof HTMLTextAreaElement || focused instanceof HTMLInputElement ?
    [focused.selectionStart, focused.selectionEnd, focused.selectionDirection] as const : undefined;
  const details = new Set([...node.querySelectorAll<HTMLDetailsElement>('details[open]')].map((item) => item.dataset.detail));
  const top = node.scrollTop;
  const history = node.querySelector('.history ul')?.scrollTop;
  node.innerHTML = html;
  rendered.set(node, html);
  for (const item of node.querySelectorAll<HTMLDetailsElement>('details')) if (details.has(item.dataset.detail)) item.open = true;
  if (history) node.querySelector('.history ul')?.scrollTo(0, history);
  if (focus) {
    const next = [...node.querySelectorAll<HTMLElement>(focusable)].find((item) => focusKey(item) === focus);
    next?.focus({ preventScroll: true });
    if ((next instanceof HTMLTextAreaElement || next instanceof HTMLInputElement) && selection && selection[0] !== null) {
      next.setSelectionRange(selection[0], selection[1], selection[2] ?? undefined);
    }
  }
  node.scrollTop = stickToBottom ? node.scrollHeight : top;
}

export function bindBoot(overlay: HTMLElement, shell: HTMLElement, afterBoot: () => void): () => void {
  let frame = 0, returnFocus: HTMLElement | undefined;
  const rail = overlay.querySelectorAll('.boot-rail li');
  const draw = (progress: number) => {
    overlay.style.setProperty('--boot-offset', String(100 * (1 - progress)));
    overlay.style.setProperty('--boot-turn', `${360 * progress}deg`);
    overlay.style.setProperty('--boot-axis', String(Math.max(0, Math.min(1, (progress - .1) / .8))));
    rail.forEach((item, index) => item.classList.toggle('lit', progress >= (index + .5) / rail.length));
  };
  const finish = () => {
    cancelAnimationFrame(frame);
    overlay.hidden = true;
    shell.inert = false;
    returnFocus?.focus({ preventScroll: true });
    afterBoot();
  };
  overlay.onclick = finish;
  document.addEventListener('keydown', (event) => {
    if (!overlay.hidden && ['Escape', 'Enter', ' '].includes(event.key)) {
      event.preventDefault();
      finish();
    }
  }, true);
  return () => {
    cancelAnimationFrame(frame);
    const focus = document.activeElement;
    returnFocus = focus instanceof HTMLElement && shell.contains(focus) ? focus : undefined;
    const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
    const start = performance.now();
    draw(reducedMotion ? 1 : 0);
    overlay.hidden = false;
    overlay.style.opacity = '1';
    shell.inert = true;
    overlay.focus();
    const tick = (now: number) => {
      const elapsed = Math.max(0, now - start), sweep = Math.min(1, elapsed / 1060);
      if (!reducedMotion) {
        draw(.34 * sweep + .33 * (1 - Math.cos(Math.PI * sweep)));
        overlay.style.opacity = String(Math.max(0, 1 - Math.max(0, elapsed - 1120) / 80));
      }
      if (elapsed >= 1200) finish();
      else frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
  };
}

export function setTheme(light: boolean, button: HTMLElement): void {
  document.documentElement.classList.toggle('theme-light', light);
  button.innerHTML = light ? `${icons.moon}深色` : `${icons.sun}浅色`;
}

export function bindInspectorResize(resize: HTMLElement, shell: HTMLElement): void {
  const setWidth = (value: number) => {
    const width = Math.max(24, Math.min(55, Math.round(value)));
    shell.style.setProperty('--inspector-width', `${width}%`);
    resize.setAttribute('aria-valuenow', String(width));
  };
  resize.onpointerdown = (event) => { if (event.button === 0) resize.setPointerCapture(event.pointerId); };
  resize.onpointermove = (event) => {
    if (resize.hasPointerCapture(event.pointerId)) setWidth((shell.getBoundingClientRect().right - event.clientX) / shell.clientWidth * 100);
  };
  resize.onkeydown = (event) => {
    if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    setWidth(Number(resize.getAttribute('aria-valuenow')) + (event.key === 'ArrowLeft' ? 2 : -2));
  };
}
