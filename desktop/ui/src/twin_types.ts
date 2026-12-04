import type { WhatIfScreen } from './what_if_types.ts';
export type TwinMode = 'live' | 'replay' | 'what_if';
export interface TwinLayout {
  zone?: string; stage_order?: number; lane_index?: number; upstream_ids?: string[]; downstream_ids?: string[];
}
export interface TwinResource { resource_id: string; role?: string; layout?: TwinLayout }
export interface TwinTelemetry {
  resource_id: string; state?: string; observed_at?: string; metrics?: Record<string, number>; telemetry_stale?: boolean; clock_anomaly?: boolean;
}
export interface TwinUnit {
  unit_id: string; position_revision: number; evidence_kind?: string; status?: string;
  current_position?: { kind: string; ref_id: string; lane_id?: string; position_index?: number } | null;
}
export interface TwinLane {
  lane_id: string; capacity: number; units: { unit_id: string; position_index: number; entered_at?: string }[];
}
export interface TwinBuffer {
  buffer_id: string; kind: string; min_lag_s: number; capacity: number; upstream_ids: string[]; downstream_ids: string[];
  lanes: TwinLane[]; occupants?: string[];
}
export interface TwinAssembly {
  parent_unit_id: string; operation_id: string; kitting_ready: boolean;
  slots: { slot_id: string; quantity: number; bound_unit_ids: string[] }[];
}
export interface TwinState {
  plant_namespace: string; snapshot_id: string; resources: TwinResource[]; buffers: TwinBuffer[];
  units: TwinUnit[]; telemetry: TwinTelemetry[]; assemblies: TwinAssembly[];
}
export interface TwinGap {
  start_at: string; end_at: string; stream_id: string; from_sequence_no: number; to_sequence_no: number; snapshot_id: string;
}
export interface TwinTimeline {
  start_at: string | null; end_at: string | null;
  keyframes: { at: string; snapshot_id: string }[];
  anchors: { at: string; event_id: string; kind: string; summary: string }[];
  data_gaps: TwinGap[];
}
export interface TwinFrame { mode: 'live' | 'replay'; at: string; state: TwinState; active_gaps: TwinGap[]; state_sha256?: string }
export interface TwinScreen {
  mode: TwinMode; at?: string; timeline?: TwinTimeline; frame?: TwinFrame; error?: string; unitPage?: number; assemblyPage?: number;
  whatIf?: WhatIfScreen; speed?: number; playing?: boolean;
}

