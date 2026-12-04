import type { TwinBuffer, TwinLayout } from './twin_types.ts';

export interface WhatIfSummary {
  run_id: string; mode: 'what_if'; evidence_kind: 'simulated'; status: string;
  plan_id: string | null; snapshot_id: string; plant_namespace: string;
  title?: string | null; created_at: string; stale_simulation: boolean; stale_reasons: string[];
}

export type WhatIfTrackName = 'baseline' | 'candidate';
type MetricValues<T> = Record<string, T | Record<string, T>>;
export type WhatIfDirection = 'improved' | 'worsened' | 'unchanged' | 'indeterminate';

export interface WhatIfCauses {
  blocking_by_buffer: Record<string, number>; starvation_by_reason: Record<string, number>;
  unmet_materials: Record<string, unknown>[]; tardy_orders: Record<string, unknown>[];
  sequence_violations: Record<string, unknown>[];
}

export interface WhatIfRun extends WhatIfSummary {
  metrics: Record<WhatIfTrackName | 'delta', MetricValues<number>>;
  improvement_direction: MetricValues<WhatIfDirection>;
  bottlenecks: Record<WhatIfTrackName, WhatIfCauses>;
  timeline: { end_s: number; anchors: Record<WhatIfTrackName, { kind: string; offset_s: number }[]> };
}

interface ForecastStation {
  resource_id: string; capacity: number; state: string; reason?: string; evidence_kind: string; layout?: TwinLayout;
  occupants: { unit_id: string; operation_id: string; state: string }[];
}
interface ForecastUnit {
  unit_id: string; evidence_kind: string; route_complete?: boolean;
  current_position?: { kind: string; ref_id: string; resource_ids?: string[]; lane_id?: string;
    position_index?: number; evidence_kind: string } | null;
}
export interface WhatIfTrack {
  mode: 'what_if'; evidence_kind: string; stations: ForecastStation[]; units: ForecastUnit[];
  buffers: (TwinBuffer & { evidence_kind: string })[];
}
export interface WhatIfFrame extends WhatIfSummary {
  offset_s: number; at: string; baseline: WhatIfTrack; candidate: WhatIfTrack;
}
export interface WhatIfDraft {
  plan_id?: string; ad_hoc_unavailable_windows?: string; material_delays?: string; horizon_s?: string;
}
export interface WhatIfPlan {
  plan_id: string; snapshot_id: string; label: string;
}
export interface WhatIfScreen {
  runs: WhatIfSummary[]; run?: WhatIfRun; frame?: WhatIfFrame; plans: WhatIfPlan[];
  offset: number; playing: boolean; speed: number; handoffReason: string; busy?: boolean;
  selectedRunId?: string; error?: string; draft?: WhatIfDraft;
}
