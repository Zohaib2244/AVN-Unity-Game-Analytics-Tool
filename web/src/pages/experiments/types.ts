// Shapes of the Remote Config, audiences, tests and AI planner reads (avn_analytics/remote_config.py,
// audiences.py, experiments.py, experiment_ai.py; request models in experiment_models.py).

export type VarType = 'int' | 'float' | 'bool' | 'string' | 'json';
export type VariableSpec = { key: string; type: VarType; default: unknown; min?: number | null; max?: number | null; allowed?: unknown[] | null; live?: boolean; description?: string };
export type Variable = VariableSpec & { min: number | null; max: number | null; allowed: unknown[] | null; live: boolean; description: string; source: string; created_at: string; updated_at: string; archived_at: string | null };

export type Targeting = { audience_id: string | null; platforms: string[]; countries: string[]; min_version: string | null; max_version: string | null };
export type Override = Targeting & { id: string; position: number; key: string; value: unknown; note: string; enabled: boolean; updated_at: string };
export type ConfigChange = { what: string; key?: string; name?: string | null; before?: unknown; after?: unknown; details?: string[] };
export type AiMode = 'off' | 'advise' | 'propose';
export type ConfigSettings = {
  holdout_percent: number; kill: boolean; ai_mode: AiMode; agent_runs_per_day: number; refresh_seconds: number;
  protect_payers: boolean; protect_new_paid_days: number; protect_countries: string[];
  ramp_percent: number; tests_at_once: number; queue_on: boolean;
};
export type Build = { platform: string | null; app_version: string | null; build: string | null; keys: string[]; first_seen: string };
export type RequestStatus = 'requested' | 'accepted' | 'declined' | 'live';
export type VariableRequest = {
  id: string; key: string; spec: VariableSpec; where_used: string; why: string; requested_by: string; via: string;
  status: RequestStatus; created_at: string; decided_by: string | null; decided_at: string | null; note: string;
};
export type ConfigOverview = {
  variables: Variable[]; overrides: Override[]; published_version: number | null; unpublished: ConfigChange[];
  settings: ConfigSettings; builds: Build[]; requests: VariableRequest[];
};
export type ConfigVersion = { version: number; published_at: string; actor: string; note: string };
export type AuditRow = { id: number; at: string; actor: string; via: string; action: string; target: string; before: unknown; after: unknown; reason: string };
export type ConfigHealth = {
  days: number; published_version: number | null; reports: number; applied: number; failed: number; failure_rate: number | null;
  sources: Record<string, number>; failure_reasons: Record<string, number>;
  by_app_version: Record<string, { applied: number; failed: number }>; on_config_version: Record<string, number>;
  builds: Build[]; tests_missing_keys: Array<{ experiment_id: string; keys: string[]; versions_without_keys: string[] }>; summary: string;
};

/* ─── audiences ─── */
export type NumberRange = { min?: number | null; max?: number | null };
export type EventCondition = { event: string; param?: string | null; values?: string[]; missing?: boolean; min_count?: number; days?: number; op?: 'eq' | 'neq' | 'contains' | 'gt' | 'gte' | 'lt' | 'lte'; value?: string | null };
export type AudienceRules = {
  platforms?: string[]; countries?: string[]; min_version?: string | null; max_version?: string | null;
  device_tiers?: Array<'low' | 'mid' | 'high'>; ram_mb?: NumberRange | null; days_since_install?: NumberRange | null;
  payer?: boolean | null; lifetime_revenue?: NumberRange | null; level_completed?: NumberRange | null; active_days?: NumberRange | null;
  days_since_seen?: NumberRange | null; media_sources?: string[]; campaigns?: string[]; organic?: boolean | null;
  events?: EventCondition[]; random_percent?: number | null;
};
export type Audience = {
  id: string; name: string; description: string; rules: AudienceRules; protected: boolean; created_by: string; via: string;
  created_at: string; updated_at: string; behaviour: boolean; members?: number | null; computed_at?: string;
  used_by_overrides: boolean; used_by_tests: string[];
};
export type AudienceList = { audiences: Audience[]; protected: { players: number; computed_at: string } | null };
export type AudiencePreview =
  | { available: false; reason: string }
  | { available: true; players_30d: number; players_7d: number; new_per_day: number; payers: number; of_players_30d: number; unchecked: string[]; note: string };

/* ─── tests ─── */
export type MetricName =
  | 'retention_d1' | 'retention_d3' | 'retention_d7' | 'retention_d14'
  | 'revenue_d1' | 'revenue_d3' | 'revenue_d7' | 'revenue_d14'
  | 'payer_d7' | 'ads_per_day' | 'sessions_per_day' | 'active_days_d7' | 'level_reached'
  | 'bad_exit_rate' | 'config_failure_rate';
export type Variant = { id: string; name: string; weight?: number; values: Record<string, unknown> };
export type Guardrail = { metric: MetricName; max_drop: number };
export type ExperimentDefinition = {
  name: string; hypothesis: string; audience_id: string | null; share_percent: number; variants: Variant[];
  goal: MetricName; guardrails: Guardrail[]; enrol: 'new' | 'all'; kind: 'ab' | 'bandit'; min_days: number; max_days: number;
  loss_threshold?: number; remove_when_protected: boolean; include_buyers?: boolean; use_learnings: boolean;
};
export type TestStatus = 'draft' | 'running' | 'finishing' | 'paused' | 'ended' | 'decided';
export type ResultState = 'waiting' | 'collecting' | 'winner' | 'control_wins' | 'inconclusive' | 'broken' | 'finishing';
export type Decision = { outcome: 'shipped' | 'shipped_to_audience' | 'kept_control'; variant: string; audience_id: string | null; note: string; by: string; at: string };
export type Experiment = ExperimentDefinition & {
  id: string; status: TestStatus; created_by: string; via: string; created_at: string; updated_at: string;
  started_at: string | null; started_by: string | null; ended_at: string | null; ended_by: string | null; end_reason: string | null;
  decision: Decision | null; ramp_until: string | null; ends_at?: string; results_at?: string; weights: Record<string, number> | null;
  summary?: string | null; state?: ResultState | null; players?: number | null;
};
export type Comparison = { control: number; variant: number; difference: number; low: number; high: number; relative: number | null; chance_better: number; expected_loss: number; standard_error: number };
export type MetricResult = {
  words: string; kind: 'rate' | 'mean'; higher_is_better: boolean; values: Record<string, number | null>;
  players: Record<string, number>; capped_at: Record<string, number>; vs_control: Record<string, Comparison>;
};
/** Whether a draft fits beside the running tests; when it doesn't, the split that makes room. */
export type RoomTest = { id: string; name: string; status: string; share_percent: number; split_percent: number; days: number | null; split_days: number | null; max_days: number; split_too_long: boolean };
export type Room = { fits: boolean; tests: RoomTest[]; same_variable: string | null };
export type Slice = { dimension: string; value: string; players: number; values: Record<string, number | null>; best_variant: string | null; chance_better: number | null };
export type Results = {
  players: number; by_variant: Record<string, number>; available: boolean; state: ResultState; summary: string;
  metrics: Record<string, MetricResult>; exposed?: number; sample_ratio?: { p_value: number | null; mismatch: boolean };
  slices?: Slice[]; recommended?: string | null; computed_at?: string;
};
export type Alert = { id: number; experiment_id: string | null; at: string; kind: string; message: string; seen: number };
/** Drafts that start by themselves, in order. `reason` says what holds one back. */
export type Queue = { on: boolean; config_paused: boolean; at_once: number; items: Array<{ id: string; added_by: string; added_at: string; reason: string | null }> };
/** Days, where `most` means "at most": the traffic is too small to estimate, so the longest length counts. */
export type QueueTimes = { id: string; days: number; most: boolean; starts_in: { days: number; most: boolean } | null; after: string | null };
export type QueuePlan = { items: QueueTimes[] };
export type ExperimentDetail = Experiment & { results: Results | null; alerts: Alert[]; queue: { position: number; reason: string | null; on: boolean; config_paused: boolean } | null };
export type ExperimentList = { experiments: Experiment[]; alerts: Alert[]; queue: Queue };
export type Plan =
  | { available: false; reason: string }
  | {
    available: true; goal: MetricName; words: string; baseline: number; sample_players: number; new_players_per_day: number;
    active_players_7d: number; share_after_holdout: number; players_needed_per_variant: number | null; days_needed: number | null; length_needed: number | null;
    detectable_change_in_42_days: number | null; summary: string;
  };

/* ─── AI ─── */
export type Goal = { id: string; name: string; metric: MetricName; target: number; audience_id: string | null; deadline: string | null; notes: string; active: boolean; created_by: string; created_at: string; updated_at: string; reviewed_at: string | null; current?: number | null; reached?: boolean | null };
export type Proposal = {
  id: string; kind: string; title: string; payload: Record<string, unknown>; reasoning: string; evidence: unknown[];
  status: string; created_by: string; via: string; created_at: string; decided_by: string | null; decided_at: string | null; note: string; result: Record<string, unknown> | null;
};
export type Inbox = { proposals: Proposal[]; variable_requests: VariableRequest[] };
export type GameProfile = {
  genre: string; core_loop: string; session_style: string; monetisation: '' | 'ads' | 'purchases' | 'both'; countries: string[];
  device_tier: '' | 'low' | 'mid' | 'high' | 'mixed'; notes: string; similar: string[]; different: string[];
};
export type ProfileRead = { profile: GameProfile | null; updated_by?: string; updated_at?: string };
export type LearningStatus = 'shipped' | 'rolled_back' | 'inconclusive' | 'rejected' | 'observation';
export type Learning = {
  id: string; game_id: string; variable: string | null; change: string; audience: string; effects: Record<string, number>;
  evidence: 'weak' | 'medium' | 'strong'; status: LearningStatus; summary: string; notes: string; experiment_id: string | null;
  players: number | null; via: string; created_by: string; created_at: string; similarity: number;
};
export type EstimateEvidence = { learning_id: string; game_id: string; summary: string; change: string; effect: number; evidence: string; similarity: number; weight: number };
export type Estimate =
  | { available: false; reason: string; baseline: number | null; cheapest_test: string | null; confidence: 'none' }
  | {
    available: true; variable: string; change: string; metric: MetricName; words: string; estimate: number; low: number; high: number;
    confidence: 'low' | 'medium' | 'high'; baseline: number | null; label: string;
    explain: { evidence: EstimateEvidence[]; arithmetic: string; assumptions: string[]; would_prove_it_wrong: string; cheapest_test: string | null };
  };
export type PlannerRun = { id: string; game_id: string; trigger: string; message: string; experiment_id: string | null; status: string; created_at: string; started_at: string | null; finished_at: string | null; chat_id: string | null; error: string | null; answer: string | null };
export type PlannerRuns = { enabled: boolean; runs: PlannerRun[] };
