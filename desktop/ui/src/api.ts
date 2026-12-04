import type { AgentConfig, AgentEvent, ApprovalTicket, Catalog, ChatSession, ConfigUpdate, Decision, ExecutionEvent, Health, KernelEvent, PlantState, SagaProgressEvent } from './types.ts';
import type { TwinFrame, TwinTimeline } from './twin_types.ts';
import type { WhatIfFrame, WhatIfRun, WhatIfSummary } from './what_if_types.ts';
import type { ReportPage } from './types.ts';

const sessionsPath = '/api/v1/agent/sessions';
const configPath = '/api/v1/agent/config';
const runsPath = '/api/v1/twin/what-if/runs';
const statusErrors: Partial<Record<number, string>> = {
  401: '工作站操作员令牌无效。', 404: '记录不存在。', 409: '审批无法完成，请刷新并确认变更状态。',
  503: '内核服务暂不可用。',
};

async function requestJson<T>(url: URL, options: RequestInit = {}): Promise<T> {
  const response = await fetch(url, { ...options, redirect: 'error', credentials: 'omit', cache: 'no-store' });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const detail = typeof body?.error === 'string' ? body.error : String(body?.error?.message ?? '');
    if (response.status === 503 && detail.includes('southbound.adapter_url') && url.pathname.startsWith('/api/v1/twin/')) {
      throw new Error('此厂区尚未启用数字孪生。请在配置中设置 southbound.adapter_url 并重启内核。');
    }
    throw new Error(/\p{Script=Han}/u.test(detail) ? detail : statusErrors[response.status] ?? `内核返回 HTTP ${response.status}。`);
  }
  return response.status === 204 ? undefined as T : response.json() as Promise<T>;
}

function read<T>(kernelUrl: string, path: string, timeout = 8000): Promise<T> {
  return requestJson(new URL(path, kernelUrl), { signal: AbortSignal.timeout(timeout) });
}

export function fetchTwinLive(kernelUrl: string): Promise<TwinFrame> {
  return read(kernelUrl, '/api/v1/twin/live');
}

export function fetchTwinTimeline(kernelUrl: string): Promise<TwinTimeline> {
  return read(kernelUrl, '/api/v1/twin/timeline');
}

export function fetchTwinReplay(kernelUrl: string, at: string): Promise<TwinFrame> {
  return read(kernelUrl, '/api/v1/twin/replay?' + new URLSearchParams({ at }));
}

export function fetchWhatIfRuns(kernelUrl: string): Promise<WhatIfSummary[]> {
  return read(kernelUrl, runsPath);
}

export function fetchWhatIfRun(kernelUrl: string, id: string): Promise<WhatIfRun> {
  return read(kernelUrl, runsPath + '/' + segment(id));
}

export function fetchWhatIfFrame(kernelUrl: string, id: string, offset: number): Promise<WhatIfFrame> {
  return read(kernelUrl, runsPath + '/' + segment(id) + '/frame?' + new URLSearchParams({ offset_s: String(offset) }));
}

export function createWhatIfRun(kernelUrl: string, plan_id: string, snapshot_id: string, assumptions: Record<string, unknown>): Promise<WhatIfRun> {
  return requestJson(new URL(runsPath, kernelUrl), { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ plan_id, snapshot_id, assumptions }), signal: AbortSignal.timeout(20000) });
}

async function mutate<T>(
  kernelUrl: string, path: string, token: string, method: 'POST' | 'DELETE', body?: unknown,
): Promise<T> {
  if (!/^http:\/\/127\.0\.0\.1(?::\d+)?(?:\/|$)/.test(kernelUrl)) {
    throw new Error('工作站内核必须使用 127.0.0.1。');
  }
  if (!token) throw new Error('请在 IUOS.exe 中执行此操作。');
  const url = new URL(path, kernelUrl);
  const headers = new Headers({ 'X-IUOS-Approval-Token': token });
  if (body !== undefined) headers.set('Content-Type', 'application/json');
  return requestJson(url, { method, headers, body: JSON.stringify(body) });
}

function segment(id: string): string {
  if (!id.trim() || id === '.' || id === '..') throw new Error('无效的记录编号。');
  return encodeURIComponent(id);
}

export function fetchHealth(kernelUrl: string): Promise<Health> {
  return read(kernelUrl, '/api/health', 20000);
}

export function fetchState(kernelUrl: string): Promise<PlantState> {
  return read(kernelUrl, '/api/v1/state', 20000);
}

export async function fetchReports(kernelUrl: string, filters: Record<string, string>): Promise<ReportPage> {
  const params = new URLSearchParams({ ...filters, reports: '1' });
  return (await read<{ reports: ReportPage }>(kernelUrl, '/api/v1/state?' + params)).reports;
}

export function cockpitRefresh(load: () => Promise<void>) {
  let current: Promise<void> | undefined, afterWrite: Promise<void> | undefined;
  function refresh(requireFresh = false): Promise<void> {
    if (!current) current = load().finally(() => { current = undefined; });
    else if (requireFresh) {
      afterWrite ??= current.then(() => { afterWrite = undefined; return refresh(); });
      return afterWrite;
    }
    return current;
  }
  return refresh;
}

export function fetchApprovals(kernelUrl: string): Promise<ApprovalTicket[]> {
  return read(kernelUrl, '/api/v1/approvals');
}

export async function submitDecision(
  kernelUrl: string, approvalId: string, approvalToken: string, decision: Decision,
): Promise<ApprovalTicket> {
  return mutate(kernelUrl, `/api/v1/approvals/${segment(approvalId)}/decision`, approvalToken, 'POST', decision);
}

export function fetchCatalog(kernelUrl: string): Promise<Catalog> {
  return read(kernelUrl, '/api/v1/catalog');
}

export function fetchAgentConfig(kernelUrl: string): Promise<AgentConfig> {
  return read(kernelUrl, configPath);
}

export function saveAgentConfig(kernelUrl: string, token: string, config: ConfigUpdate): Promise<AgentConfig> {
  return mutate(kernelUrl, configPath, token, 'POST', config);
}

export function fetchSessions(kernelUrl: string): Promise<ChatSession[]> {
  return read(kernelUrl, sessionsPath);
}

export function createSession(kernelUrl: string, token: string, title = '新对话'): Promise<ChatSession> {
  return mutate(kernelUrl, sessionsPath, token, 'POST', { title });
}

export async function deleteSession(kernelUrl: string, token: string, id: string): Promise<void> {
  await mutate(kernelUrl, `${sessionsPath}/${segment(id)}`, token, 'DELETE');
}

export async function sendChatMessage(kernelUrl: string, token: string, id: string, text: string): Promise<ChatSession> {
  return mutate(kernelUrl, `${sessionsPath}/${segment(id)}/messages`, token, 'POST', { text });
}

export async function cancelChatSession(kernelUrl: string, token: string, id: string): Promise<ChatSession> {
  return mutate(kernelUrl, `${sessionsPath}/${segment(id)}/cancel`, token, 'POST');
}

const sagaStatuses = new Set(['pending', 'running', 'committed', 'rolling_back', 'rolled_back', 'recovery_required']);
function validSagaProgress(data: Omit<SagaProgressEvent, 'type'>): boolean {
  return typeof data?.tx_id === 'string' && typeof data.approval_id === 'string' && sagaStatuses.has(data.status)
    && Array.isArray(data.steps) && data.steps.every((step) => typeof step?.step_id === 'string'
      && typeof step.adapter === 'string' && sagaStatuses.has(step.status)
      && (step.error === null || typeof step.error === 'string'));
}

export function subscribeEvents(
  kernelUrl: string, onEvent: (event: KernelEvent) => void, onConnection: (connected: boolean) => void,
): EventSource {
  const source = new EventSource(new URL('/api/v1/events', kernelUrl), { withCredentials: false });
  for (const type of ['approval.staged', 'approval.resolved', 'agent.event', 'saga.progress', 'execution.started', 'execution.completed', 'twin.updated'] as const) {
    source.addEventListener(type, (event) => {
      if (!(event instanceof MessageEvent)) return;
      let data: ApprovalTicket & Omit<AgentEvent, 'type'> & Omit<SagaProgressEvent, 'type'> & Omit<ExecutionEvent, 'type'>;
      try { data = JSON.parse(event.data); } catch { return; }
      if (type === 'twin.updated') {
        if (data && typeof data === 'object') onEvent({ type });
      } else if (type === 'agent.event') {
        if (typeof data?.session_id === 'string' && data.session?.id === data.session_id && Array.isArray(data.session.messages)) {
          onEvent({ type, session_id: data.session_id, session: data.session });
        }
      } else if (type === 'saga.progress') {
        if (validSagaProgress(data)) {
          onEvent({ type, tx_id: data.tx_id, approval_id: data.approval_id, status: data.status, steps: data.steps });
        }
      } else if (type === 'execution.started' || type === 'execution.completed') {
        if (typeof data?.execution_id === 'string' && data.execution_id) onEvent({ type, execution_id: data.execution_id });
      } else if (typeof data?.approval_id === 'string') {
        onEvent({ type, ticket: data });
      }
    });
  }
  source.onopen = () => onConnection(true);
  source.onerror = () => onConnection(false);
  return source;
}
