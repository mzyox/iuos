export interface BootConfig {
  kernelUrl: string;
  workspaceRoot: string;
  approvalToken: string;
}

declare global {
  interface Window { __IUOS_BOOT__?: BootConfig }
}

export interface Health {
  ok: boolean;
  service: string;
  plant_namespace: string;
  ring0_chain_valid: boolean;
  adapters: Record<string, { ready: boolean; detail: string; checked_at: string }>;
}

export type ResourceState = 'idle' | 'running' | 'degraded' | 'stopped' | 'maintenance' | 'locked' | 'unknown';
type ResourceDimension = 'equipment' | 'human' | 'material' | 'energy' | 'time' | 'space';
export type Json = string | number | boolean | null | Json[] | { [key: string]: Json };

export interface Resource {
  resource_id: string;
  dimension: ResourceDimension;
  role: string;
  capabilities: string[];
  state: ResourceState;
  capacity: number;
  metrics: Record<string, number>;
}

export interface Telemetry {
  resource_id: string;
  observed_at: string;
  state: ResourceState;
  measurements: Record<string, Json>;
}

export interface AuditEntry {
  seq: number;
  timestamp: string;
  actor: string;
  action: string;
  subject_id: string;
  payload_digest: string;
  prev_hash: string;
  entry_hash: string;
}

export type ApprovalStatus = 'pending' | 'dispatching' | 'committed' | 'rejected' | 'rolled_back' | 'recovery_required' | 'expired';
export interface ScheduledOperation {
  order_id: string;
  operation_id: string;
  resource_ids: string[];
  starts_at: string;
  ends_at: string;
  start_min: number;
  end_min: number;
  duration_min: number;
  duration_s?: number;
  quantity?: number | null;
  unit_id?: string;
}
export interface ReportAction { target: string; operation?: string; payload: Record<string, string | number | null> }
export interface ReportReview {
  owner?: string; retain_until_unix?: number; source_cert_id?: string; original_approval_id?: string;
  prerequisite?: string; actions?: ReportAction[]; prerequisite_recovery?: ReportAction[];
}
export interface ApprovalTicket {
  approval_id: string;
  plan_id: string;
  snapshot_id?: string;
  cert_id: string;
  change_digest: string;
  reason: string;
  expires_at_unix: number;
  status: ApprovalStatus;
  created_at: string;
  tx_id: string | null;
  epoch: number;
  decision_note: string;
  operations?: ScheduledOperation[];
  plant_timezone?: string;
  makespan_min?: number;
  makespan_s?: number;
  ad_hoc_unavailable_windows?: { resource_id: string; starts_at: string; ends_at: string; reason: string }[];
  allow_tardiness?: boolean;
  tardiness_s?: Record<string, number>;
  total_tardiness_s?: number;
  structured_text?: string;
  standby_resources?: string[];
  control_reconciliation?: Record<string, {
    resources: string[]; observed: string; runtime: string; restore: string; resume: boolean;
  }>;
  record_reconciliation?: ReportReview | Record<string, Record<string, {
    current: unknown; revision: string | null; restore: unknown;
  }>>;
  receipts: { adapter: string; before_versions: Record<string, string>;
    after_versions: Record<string, string>; compensation: Record<string, Json> }[];
}

export interface Diagnostics {
  allocation_faults: { order_id: string; operation_id: string; resource_id: string;
    state: ResourceState; spindle_temp_c: number | null; overheated: boolean; stale?: boolean; missing_telemetry?: boolean }[];
  process_version_drift: { order_id: string; operation_id?: string; resource_id?: string;
    source: string; expected_version: string; observed_version: string }[];
  capability_gaps: { order_id: string; process_id?: string; operation_id?: string;
    reason?: string; missing_roles?: string[]; required_capabilities?: string[] }[];
}

interface MaterialReceipt {
  id: string;
  quantity: number;
  available_at?: string;
  available_s: number;
  source_doc: string;
}

interface MaterialShortage {
  item: string;
  shortage_qty: number;
  orders: string[];
  latest_consume_s: number;
  next_supply: MaterialReceipt | null;
}

export interface ScheduleWindow {
  order_id: string; operation_id: string; resource_ids: string[]; starts_at: string; ends_at: string;
}

export interface PlanningSnapshot {
  date: string;
  shift_start: string;
  shift_started_at?: string;
  timezone?: string;
  unit_count: number;
  opening_buffers: Record<string, number>;
  lines: Record<string, { stage: string; cycle_s: number; capacity: number; initial_setup: string }>;
  candidate_plan: { verified?: boolean; plan_id: string; snapshot_id?: string; status: string; makespan_s: number; total_cost: number;
    has_baseline?: boolean; stability_metrics?: Record<string, number>; dispatch_executable?: boolean;
    pending_external_actions?: Json[]; assembly_rebindings?: Json[];
    material_lot_allocations?: { order_id: string; supply_id: string; allocated_quantity: number }[];
    lexicographic_stages?: { stage_name: string; status: string; objective_value?: number; best_bound?: number }[];
    schedules?: Record<string, ScheduleWindow> } | null;
  materials?: { supplies: (MaterialReceipt & { item: string })[] };
  material_shortages?: MaterialShortage[];
}

interface ScenarioStatistics { on_time?: { rate: number }; blocked?: { rate: number };
  censored_samples?: number; makespan_s?: { p90?: number } }
export interface PlanningReport {
  report_id: string; status: string; stale: boolean; kind: string; snapshot_id?: string; plan_id?: string; run_id?: string;
  feasible?: boolean; pending_action_count?: number; assembly_changes?: number; candidate_dispatch_executable?: boolean;
  material_claim_count?: number; proof_level?: string; baseline_plan_id?: string; makespan_s?: number;
  certificate?: { cert_id: string; verified: boolean; smt_status: string }; detail_truncated?: boolean;
  conflicts?: { constraint: string; object_id: string }[]; unsupported?: Record<string, string[]>;
  shortages?: { item: string; orders: string[]; shortage_qty: number; latest_consume_s: number }[];
  shortage_count?: number; conflict_count?: number; batch_count?: number; pending_kinds?: string[];
  comparison_unavailable?: string;
  production_batches?: { batch_id: string; resource_id?: string; release_s: number; member_instance_ids: string[]; member_count: number }[];
  evaluated?: number; domain_size?: number; top_k_proven?: boolean;
  prescriptions?: { rank_proven: boolean; certificate?: { cert_id: string }; actions: { kind: string; object_id: string; delta_s: number }[] }[];
  completed_pairs?: number; requested_pairs?: number; sampling_version?: string; scenario_cert?: string;
  original?: ScenarioStatistics; hardened?: ScenarioStatistics;
  coverage?: Record<string, { maturity: string; admission_scope?: string; solver: string; verifier: string; twin: string }>; coverage_version?: string;
}
export interface ReportPage { items: PlanningReport[]; total: number; offset: number; limit: number; next_offset: number | null;
  plant_namespace: string; compared_snapshot_id?: string }
export interface PlantState {
  reports?: ReportPage;
  retention_alerts?: { approval_id: string; deadline_elapsed: boolean; retain_until_unix: number; owner: string }[];
  plant_namespace: string;
  synced_at: string;
  snapshot_cached?: boolean;
  planning?: PlanningSnapshot;
  resources: Record<string, Resource>;
  orders: Record<string, { order_id: string; item_id: string; quantity: number; process_id: string;
    due_at: string; priority: number; due_minutes: number; external_id: string }>;
  processes: Record<string, { process_id: string; version: string; operations: {
    operation_id: string; name: string; duration_min: number; required_roles: string[];
    required_capabilities: string[]; predecessor_ids: string[]; parameters: Record<string, Json> }[];
    parameters: Record<string, Json> }>;
  schedules: Record<string, ScheduleWindow & { allocation_id: string; start_min: number; end_min: number;
    quantity?: number | null }>;
  executions: Record<string, { execution_id: string; order_id: string; operation_id: string;
    state: string; completed_quantity: number; resource_id: string; process_version: string;
    starts_at?: string; ends_at?: string; actual_starts_at?: string; actual_ends_at?: string; unit_id?: string }>;
  telemetry: Telemetry[];
  control: Record<string, { resource_id: string; program_version: string; observed_at: string;
    registers: Record<string, number> }>;
  diagnostics: Diagnostics;
  pending_approvals: ApprovalTicket[];
  recent_approvals: ApprovalTicket[];
  recent_audit: AuditEntry[];
}

export interface Decision { approved: boolean; actor: string; decision_note: string }
export interface ApprovalEvent { type: 'approval.staged' | 'approval.resolved'; ticket: ApprovalTicket }
export type SagaStatus = 'pending' | 'running' | 'committed' | 'rolling_back' | 'rolled_back' | 'recovery_required';
export interface SagaProgressEvent {
  type: 'saga.progress';
  tx_id: string;
  approval_id: string;
  status: SagaStatus;
  steps: { step_id: string; adapter: string; status: SagaStatus; error: string | null }[];
}

export interface Catalog {
  workspace_root: string;
  plant_namespace: string;
  adapters: { key: string; code: string; name: string; software: string; protocol: string; endpoint: string }[];
  skills: { name: string; title?: string; description: string; path: string }[];
  tools: { name: string; title?: string; description: string; inputSchema: Json }[];
}

export interface ModelSettings {
  provider_mode: 'deepseek' | 'custom';
  api: 'openai-completions' | 'anthropic-messages' | 'openai-responses';
  base_url: string;
  model: string;
}

export interface AgentConfig extends ModelSettings {
  has_api_key: boolean;
  api_key_masked: string;
  dsh_available: boolean;
  dsh_running: boolean;
  dsh_error: string | null;
}

export interface ConfigUpdate extends ModelSettings { api_key?: string; clear_api_key: boolean }
export interface ToolStep {
  call_id: string;
  name: string;
  arguments: Json;
  status: 'running' | 'completed' | 'error';
  latency_ms?: number;
  result_preview?: string;
}

export interface ChatMessage {
  id: string;
  role: 'assistant' | 'user';
  content: string;
  created_at: string;
  thinking?: string;
  streaming?: boolean;
  latency_ms?: number;
  error?: string;
  tool_steps?: ToolStep[];
}

export interface ChatSession {
  id: string;
  title: string;
  status: 'running' | 'idle';
  created_at: string;
  updated_at: string;
  messages: ChatMessage[];
}

export interface AgentEvent { type: 'agent.event'; session_id: string; session: ChatSession }
export interface ExecutionEvent { type: 'execution.started' | 'execution.completed'; execution_id: string }
export type KernelEvent = ApprovalEvent | AgentEvent | SagaProgressEvent | ExecutionEvent | { type: 'twin.updated' };
export type View = 'workbench' | 'adapters' | 'skills' | 'twin';
export type InspectorTab = 'reasoning' | 'resources' | 'operations' | 'reports' | 'audit';
