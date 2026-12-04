import { icons } from './icons.ts';
import { fetchReports } from './api.ts';
import { cancelChatSession, cockpitRefresh, createSession, deleteSession, fetchAgentConfig, fetchCatalog, fetchHealth, fetchSessions, fetchState, saveAgentConfig, sendChatMessage, subscribeEvents } from './api.ts';
import { renderAdaptersView, renderHealth, renderSkillsView } from './render_cockpit.ts';
import { bindBoot, bindInspectorResize, bindShortcuts, applyIcon, paint, paintInspector, renderCommandPalette, renderModelModal, renderModelStatus, renderSidebar, renderWorkbench, setTheme, tabTitles, updateComposerButtons, viewTitles } from './render_chat.ts';
import { renderTwin } from './render_twin.ts';
import { createWorkstationApprovals } from './workstation_approvals.ts';
import { bindTwinControls } from './twin_controls.ts';
import { createTwinController } from './twin_controller.ts';
import type { AgentConfig, Catalog, ChatSession, ConfigUpdate, Health, InspectorTab, KernelEvent, PlantState, View } from './types.ts';

const { kernelUrl, workspaceRoot, approvalToken } = window.__IUOS_BOOT__ ??
  { kernelUrl: location.origin, workspaceRoot: '', approvalToken: '' };
delete window.__IUOS_BOOT__;
const byId = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;
const shell = byId('shell');
const chat = byId<HTMLTextAreaElement>('chat-input');
const approvals = byId<HTMLDialogElement>('approvals');
const model = byId<HTMLDialogElement>('model-modal');
const overlay = byId('boot-overlay');
const playBoot = bindBoot(overlay, shell, () => workstation.autoOpen());
bindInspectorResize(byId('resize'), shell);
const commands = byId<HTMLDialogElement>('command-modal');
const search = byId<HTMLInputElement>('command-search');
applyIcon(document.body.dataset.icon ?? '', byId<HTMLImageElement>('boot-icon'));
const limit = Number(document.querySelector<HTMLMetaElement>('meta[name="iuos-spindle-limit"]')?.content ?? 78);

let catalog: Catalog | null = null, health: Health | null = null, plant: PlantState | null = null;
let config: AgentConfig | null = null, view: View = 'workbench', tab: InspectorTab = 'reasoning';
let active: string | undefined, selectedMessage: string | undefined;
let sidebarOpen = !matchMedia('(max-width: 800px)').matches, inspectorOpen = false;
const sessions = new Map<string, ChatSession>();
const sessionChanges = new Map<string, number>();
let sessionRevision = 0, listRevision = 0, configRevision = 0;
let sending = false, stopping = false, savingConfig = false;
const refresh = cockpitRefresh(loadCockpit);
let creating: Promise<ChatSession> | undefined;
const workstation = createWorkstationApprovals({
  kernelUrl, token: approvalToken, dialog: approvals,
  allowed: (ticket) => !twin.locked && (!twin.simulating || twin.simulation.eligible(ticket)),
  confirm: async (ticket) => {
    if (!twin.simulating) return !twin.locked;
    await twin.simulation.refreshStatus();
    return twin.simulating && twin.simulation.eligible(ticket);
  },
  auto: () => !twin.locked && !twin.simulating && overlay.hidden,
  changed: () => { if (twin.simulating) paintTwin(); }, committed: () => { void refresh(true); },
});
function paintTwin() {
  shell.classList.toggle('twin-history', twin.locked);
  paint('twin-view', renderTwin(twin.model));
}
const twin = createTwinController(kernelUrl, paintTwin, {
  tickets: () => workstation.tickets(), candidate: () => plant?.planning?.candidate_plan,
  open: (ticket) => workstation.showApprovals(ticket), refresh: () => refresh(true),
});
bindTwinControls(byId('twin-view'), twin);
let twinTimer: number | undefined;

function switchView(next: View): void {
  view = next;
  if (next === 'twin') void twin.select('live');
  else { twin.leave(); shell.classList.remove('twin-history'); }
  render();
}

function render(): void {
  const session = active ? sessions.get(active) : undefined;
  const root = catalog?.workspace_root || workspaceRoot;
  byId('workspace-path').textContent = root.split(/[\\/]+/).filter(Boolean).slice(-2).join(' / ') || '工作区';
  byId('workspace-path').title = root;
  byId('sidebar').hidden = !sidebarOpen;
  byId('expand-sidebar').hidden = sidebarOpen;
  byId('inspector').hidden = !inspectorOpen;
  byId('inspect-button').setAttribute('aria-expanded', String(inspectorOpen));
  paint('inspect-button', `${inspectorOpen ? icons.panelRightClose : icons.panelRightOpen}检视器`);
  byId('view-title').textContent = (view === 'workbench' && session?.title) || viewTitles[view];
  paint('health', renderHealth(health));
  paint('sidebar-body', renderSidebar(catalog, health, [...sessions.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at)), active, view));
  paint('model-card', renderModelStatus(config));
  byId('model-card').title = config?.model ?? '';
  byId('workbench').hidden = view !== 'workbench';
  byId('adapters-view').hidden = view !== 'adapters';
  byId('skills-view').hidden = view !== 'skills';
  byId('twin-view').hidden = view !== 'twin';
  const body = byId('chat-body');
  const follow = body.scrollHeight - body.scrollTop - body.clientHeight < 72;
  byId('workbench').classList.toggle('is-home', !session?.messages.length);
  if (view === 'workbench') paint('chat-body', renderWorkbench(session), follow);
  if (view === 'adapters') paint('adapter-cards', renderAdaptersView(catalog, health, plant));
  if (view === 'skills') paint('skills-view', renderSkillsView(catalog));
  byId('model-notice').hidden = config?.has_api_key !== false;
  updateComposerButtons(chat, session?.status === 'running', sending, stopping);
  if (inspectorOpen && !twin.locked) paintInspector(tab, session, selectedMessage, plant, health, limit);
}
function recordSession(id: string, session?: ChatSession): void {
  sessionChanges.set(id, ++sessionRevision);
  if (session) sessions.set(id, session);
  else sessions.delete(id);
  render();
}
async function refreshSessions(): Promise<void> {
  const started = sessionRevision, request = ++listRevision;
  const list = await fetchSessions(kernelUrl).catch(() => null);
  if (!list || request !== listRevision) return;
  const received = new Map(list.map((session) => [session.id, session]));
  for (const id of new Set([...sessions.keys(), ...received.keys()])) {
    if ((sessionChanges.get(id) ?? 0) > started) continue;
    const session = received.get(id);
    if (session) sessions.set(id, session);
    else sessions.delete(id);
  }
  render();
}
async function loadCockpit(): Promise<void> {
  byId('refresh').setAttribute('aria-busy', 'true');
  const revision = configRevision;
  await Promise.all([
    fetchHealth(kernelUrl).catch(() => null).then((data) => { health = data; }),
    fetchState(kernelUrl).catch(() => null).then((data) => { plant = data; }),
    fetchAgentConfig(kernelUrl).catch(() => null).then((data) => { if (data && revision === configRevision) config = data; }),
    workstation.refresh(),
  ]);
  byId('refresh').removeAttribute('aria-busy');
  if (twin.simulating) paintTwin();
  render();
}

function feedback(id: string, message = ''): void {
  byId(id).textContent = message;
  byId(id).hidden = !message;
}
function report(error: unknown, id = 'chat-error'): void {
  feedback(id, error instanceof Error ? error.message : '操作失败，请重试。');
}
function activate(id: string | undefined): void {
  active = id;
  selectedMessage = undefined;
  feedback('chat-error');
  switchView('workbench');
  const body = byId('chat-body');
  body.scrollTop = body.scrollHeight;
  chat.focus();
}
function newSession(): Promise<ChatSession> {
  return creating ??= createSession(kernelUrl, approvalToken).then((session) => {
    recordSession(session.id, session);
    void refreshSessions();
    return session;
  }).finally(() => { creating = undefined; });
}
function handleEvent(event: KernelEvent): void {
  if (event.type === 'twin.updated') {
    if (twin.simulating) { void twin.simulation.refreshStatus(); return; }
    if (view === 'twin' && !twin.locked) twinTimer ??= window.setTimeout(() => { twinTimer = undefined; void twin.refreshLive(); }, 100);
    return;
  }
  if ('execution_id' in event) { if (view !== 'twin' || twin.simulating) void refresh(true); return; }
  if (event.type === 'agent.event') return recordSession(event.session_id, event.session);
  if (event.type === 'saga.progress') return workstation.progress(event);
  if (twin.simulating) void twin.simulation.refreshStatus();
  workstation.event(event);
}

let reportRequest = 0;
async function showReportPage(offset: string) {
  if (!plant || tab !== 'reports' || twin.locked) return;
  const requestId = ++reportRequest, initial = plant;
  const page = await fetchReports(kernelUrl, { offset, plant_namespace: plant.plant_namespace });
  if (plant !== initial || requestId !== reportRequest || page.plant_namespace !== plant.plant_namespace) return;
  plant.reports = page;
  render();
}

function act(action: string, target?: HTMLButtonElement): void {
  if (action !== 'close' && target?.closest('#command-modal')) commands.close();
  if (Object.hasOwn(viewTitles, action)) return switchView(action as View);
  if (twin.locked && (['inspector', 'new', 'model', 'stop-chat'].includes(action) || Object.hasOwn(tabTitles, action))) return;
  if (Object.hasOwn(tabTitles, action)) { tab = action as InspectorTab; inspectorOpen = true; render(); return; }
  switch (action) {
    case 'report-page': void showReportPage(target?.dataset.offset ?? '0').catch(report); break;
    case 'new': void newSession().then((session) => activate(session.id), report); break;
    case 'stop-chat': void stopChat(); break;
    case 'sidebar':
      sidebarOpen = !sidebarOpen; render();
      (sidebarOpen ? byId('sidebar').querySelector('button') : byId('expand-sidebar'))?.focus();
      break;
    case 'inspector': inspectorOpen = !inspectorOpen; render(); if (!inspectorOpen) byId('inspect-button').focus(); break;
    case 'queue': workstation.showApprovals(); if (target?.closest('#approvals')) byId('approvals').querySelector('button')?.focus(); break;
    case 'model': if (!model.open) { model.innerHTML = renderModelModal(config); model.showModal(); } break;
    case 'commands': search.value = ''; paint('command-results', renderCommandPalette('')); commands.showModal(); break;
    case 'boot': playBoot(); break;
    case 'theme': {
      const light = !document.documentElement.classList.contains('theme-light');
      setTheme(light, byId('theme-button'));
      try { localStorage.setItem('iuos-theme', light ? 'light' : 'dark'); } catch { /* Storage can be unavailable. */ }
      break;
    }
    case 'refresh': if (view === 'twin') void twin.select(twin.model.mode); else void refresh(); break;
    case 'close': target?.closest('dialog')?.close(); break;
  }
}

document.onclick = (event) => {
  const button = (event.target as Element).closest<HTMLButtonElement>('button');
  if (!button || button.disabled) return;
  const { action, session, message, ticket: ticketId, delete: deleted } = button.dataset;
  if (action) act(action, button);
  else if (session) activate(session);
  else if (message) { selectedMessage = message; act('reasoning'); }
  else if (ticketId) workstation.openId(ticketId);
  else if (!twin.locked && deleted && sessions.get(deleted)?.status === 'idle') {
    void deleteSession(kernelUrl, approvalToken, deleted).then(() => {
      recordSession(deleted);
      if (active === deleted) activate(undefined);
    }, report);
  }
};

bindShortcuts(chat, search, overlay, act);

document.addEventListener('submit', async (event) => {
  const form = event.target as HTMLFormElement;
  event.preventDefault();
  if (twin.locked) return;
  if (form.id === 'chat-form') await postChat();
  else if (form.id === 'model-form') await postConfig(form);
  else if (form.id === 'decision-form' && event.submitter) await workstation.decide(form, event.submitter);
});

async function postChat(): Promise<void> {
  const draft = chat.value, text = draft.trim(), startingId = active, session = startingId ? sessions.get(startingId) : undefined;
  if (!text || sending || session?.status === 'running') return;
  if (config?.has_api_key === false) return feedback('chat-error', '请先配置模型密钥。');
  sending = true;
  feedback('chat-error');
  render();
  try {
    const id = session?.id ?? (await newSession()).id;
    if (!session && active === startingId) active = id;
    const revision = sessionChanges.get(id);
    const posted = await sendChatMessage(kernelUrl, approvalToken, id, text);
    if (sessionChanges.get(id) === revision) recordSession(id, posted);
    if (chat.value === draft) chat.value = '';
  } catch (error) { report(error); }
  finally { sending = false; render(); void refreshSessions(); }
}
async function stopChat(): Promise<void> {
  const id = active;
  if (!id || stopping || sessions.get(id)?.status !== 'running') return;
  const revision = sessionChanges.get(id);
  stopping = true;
  feedback('chat-error'); render();
  try {
    const stopped = await cancelChatSession(kernelUrl, approvalToken, id);
    if (sessionChanges.get(id) === revision) recordSession(id, stopped);
  } catch (error) { if (active === id) report(error); }
  finally { stopping = false; render(); void refreshSessions(); }
}
async function postConfig(form: HTMLFormElement): Promise<void> {
  if (savingConfig) return;
  savingConfig = true;
  const fields = new FormData(form), clear = fields.has('clear_api_key'), key = String(fields.get('api_key') ?? '');
  const payload = { ...Object.fromEntries(fields), clear_api_key: clear, api_key: clear ? '' : key || undefined } as ConfigUpdate;
  form.setAttribute('aria-busy', 'true');
  feedback('model-feedback', '正在保存设置…');
  try {
    config = await saveAgentConfig(kernelUrl, approvalToken, payload);
    configRevision++;
    if (form.isConnected && model.open) model.close();
    render();
  }
  catch (error) { if (form.isConnected) report(error, 'model-feedback'); }
  finally { savingConfig = false; form.removeAttribute('aria-busy'); }
}
approvals.addEventListener('keydown', (event) => { if (event.key === 'Enter' && event.target instanceof HTMLInputElement) event.preventDefault(); });
search.oninput = () => paint('command-results', renderCommandPalette(search.value));
for (const dialog of [approvals, model, commands]) dialog.addEventListener('close', () => workstation.autoOpen());
const stream = subscribeEvents(kernelUrl, handleEvent, (online) => { if (online) { void refreshSessions(); void workstation.refresh(); if (twin.simulating) void twin.simulation.refreshStatus(); } });
const timer = window.setInterval(() => { if (view !== 'twin') void refresh(); }, 10000);
const staleClock = window.setInterval(() => { void twin.refreshLive(); }, 1000);
window.addEventListener('pagehide', () => { twin.leave(); stream.close(); clearInterval(timer); clearInterval(staleClock); clearTimeout(twinTimer); workstation.dispose(); }, { once: true });
try { setTheme(localStorage.getItem('iuos-theme') === 'light', byId('theme-button')); } catch { setTheme(false, byId('theme-button')); }
void fetchCatalog(kernelUrl).then((data) => { catalog = data; render(); }, () => {});
void refreshSessions();
void refresh();
render();
playBoot();
