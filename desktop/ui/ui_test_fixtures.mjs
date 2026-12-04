import { strict as assert } from 'node:assert';
import { icons } from './src/icons.ts';

export const payload = `"><img src=x onerror='alert(1)'>&`;
export const escaped = '&quot;&gt;&lt;img src=x onerror=&#39;alert(1)&#39;&gt;&amp;';
export const base = 'http://127.0.0.1:8000';
export const now = '2026-11-30T08:00:00Z';
export const ticket = {
  approval_id: 'approval /?#', plan_id: 'plan-123', cert_id: 'cert-123', change_digest: 'sha256:abc',
  reason: payload, expires_at_unix: Math.floor(Date.now() / 1000) + 3600, status: 'pending', created_at: now, tx_id: null,
  epoch: 0, decision_note: '', receipts: [],
};
export const progress = {
  tx_id: 'saga-1', approval_id: ticket.approval_id, status: 'rolling_back', steps: [
    { step_id: 'schedule', adapter: 'schedule', status: 'rolling_back', error: null },
    { step_id: 'execution', adapter: 'execution', status: 'committed', error: null },
    { step_id: `control:${payload}`, adapter: 'control', status: 'recovery_required', error: payload },
  ],
};
export const diagnostics = { allocation_faults: [], process_version_drift: [], capability_gaps: [] };
export const plant = { resources: {}, orders: {}, processes: {}, schedules: {}, executions: {}, control: {}, diagnostics, telemetry: [] };
export const config = {
  provider_mode: 'custom', api: 'anthropic-messages', base_url: payload, model: payload,
  has_api_key: true, api_key_masked: payload, dsh_available: true, dsh_running: false, dsh_error: payload,
};
export const step = { call_id: payload, name: payload, arguments: { input: payload }, status: 'error', latency_ms: 26, result_preview: payload };
export const assistant = {
  id: payload, role: 'assistant', content: `**结果** ${payload}`, thinking: payload,
  streaming: true, error: payload, latency_ms: 1200, tool_steps: [step],
};
export const session = { id: payload, title: payload, status: 'running', messages: [{ role: 'user', content: payload }, assistant] };

export function safeMarkup(html, ...parts) {
  assert.ok(html.includes(escaped), 'untrusted text survives as HTML entities');
  const withoutTrustedIcons = Object.values(icons).reduce((markup, svg) => markup.replaceAll(svg, ''), html);
  assert.doesNotMatch(withoutTrustedIcons, /<img\b|<script\b|<iframe\b|<svg\b/i);
  for (const part of parts) assert.ok(html.includes(part), part);
}
