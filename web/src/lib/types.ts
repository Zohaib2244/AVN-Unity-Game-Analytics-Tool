// Shapes the admin API returns (only the fields the website reads).
import type { ConditionGroup } from './conditions';

export type Game = {
  id: string;
  name: string;
  bundle_id: string;
  platform: string;
  notes?: string | null;
  archived_at?: string | null;
  created_at: string;
  icon_updated_at?: string | null;
  workspace_id?: string;
  events?: number;
  last_event?: string | null;
  today?: number;
  dau_today?: number;
  dau_yesterday?: number;
  anonymous_today?: number;
  /** What the game's files take on disk. */
  storage_bytes?: number;
  /** Experimental features an admin has switched on for this game (Experimental features page). */
  features?: { remote_config?: boolean };
};

export type WorkspaceMembership = { id: string; name: string; role: 'admin' | 'lead' | 'member' | string; /** Whether this person may use NutBot here (admins always; leads and members by the workspace's access setting). */ nutbot?: boolean; nutbot_access?: 'admins' | 'leads' | 'everyone' | string };

export type Me = {
  is_admin: boolean;
  can_manage_team: boolean;
  workspaces: WorkspaceMembership[];
  email: string;
  name: string;
  source: 'local' | 'lan' | string;
  /** Connect requests waiting for a decision; only sent to admins. */
  pending_requests?: number;
};

export type AnalyticsThresholds = { levels_min_players: number; funnels_min_players: number; retention_min_users: number };

export type Overview = {
  games: Game[];
  totals_ready?: boolean;
  events: number | null;
  today: number | null;
  dau_today: number | null;
  anonymous_today: number | null;
  storage_bytes?: number;
  timezone_offset_minutes: number;
  active_keys: number;
  ingest_url: string;
  analytics_thresholds: AnalyticsThresholds;
};

export type GameDetail = Game & {
  /** What the game's batches last said sent them (the SDK and the editor plugin). */
  sdk_version?: string | null;
  plugin_version?: string | null;
  sdk_seen_at?: string | null;
  event_names: number | null;
  storage_bytes: number;
  first_event: string | null;
  definitions: number;
  analytics_thresholds: AnalyticsThresholds & { levels_override?: number | null; funnels_override?: number | null; retention_override?: number | null };
};

export type DayCount = { day: string; events: number };
export type Health = { total: number; days: DayCount[] };

/* ─── Game management (API keys, environment fixes, per-game access) ─── */
/** A game's one collection key (`GET /v1/games/{id}/key`). */
export type ApiKey = { id: string; prefix: string; api_key: string; created_at: string };
export type EnvironmentSeen = { environment: string; app_version: string | null; build: string | null; players: number; events: number; fix?: string | null };
export type EnvironmentFix = { id: string; from_environment: string; to_environment: string; app_version: string | null; build: string | null };
export type EnvironmentFixes = { seen: EnvironmentSeen[]; fixes: EnvironmentFix[] };
export type AccessPerson = { email: string; name?: string | null; role: string; has_access: boolean; all_games?: boolean };

/* ─── Team, workspaces, server status and settings ─── */
export type TeamPerson = {
  email: string;
  name?: string | null;
  admin: boolean;
  /** workspace id → role in it */
  memberships: Record<string, string>;
  game_ids: string[];
  /** workspace ids where this member is set to every game, later ones too */
  all_games: string[];
  last_seen_at?: string | null;
};

export type AuditEntry = { at: string; actor: string; action: string; detail: string; game_id?: string | null };

export type WorkspaceItem = { id: string; name: string; games: number; members: number; nutbot_access: 'admins' | 'leads' | 'everyone' | string };

export type McpKey = {
  id: string; name: string; secret: string; workspace_ids: string[]; game_ids: string[]; url_access: boolean; can_write: boolean; can_run_tests: boolean; can_edit_config: boolean; enabled: boolean;
  created_at: string; last_used_at: string | null; calls: number; endpoint: string; link: string | null; workspaces: number; games: number;
};
export type McpKeyList = { enabled: boolean; keys: McpKey[] };

export type SdkInfo = { filename: string; size: number; sha256: string };

export type ProcessingPending = { facts_remaining?: number };
export type ProcessingFacts = { ready: boolean; phase?: string; done?: number; total?: number };
export type ProcessingGame = { name: string; facts: ProcessingFacts };
export type ProcessingStatus = {
  state: 'running' | 'catching_up' | 'starting' | 'stopping' | 'stopped' | 'unavailable' | string;
  desired: 'running' | 'stopped' | string;
  changed_by: string;
  changed_at: string;
  worker?: { heartbeat_at?: string | null; heartbeat_age_seconds?: number; job?: string | null; game?: string | null } | null;
  pending?: ProcessingPending;
  last_success_at?: string | null;
  error?: string | null;
  errors: Array<{ game?: string | null; at: string; message: string }>;
  games: ProcessingGame[];
};

/* ─── Game overview (/insights/summary) ─── */
export type OverviewDay = { day: string; players: number; sessions: number; events: number };
export type OverviewMeasure = 'players' | 'sessions' | 'events';
export type OverviewBreakdownRow = { value: string; events: number; players: number };
/** Players by device language; "unknown" (last) is a build whose SDK doesn't send it. */
export type OverviewLanguageRow = { value: string; players: number };
export type OverviewTopEvent = { name: string; events: number; players: number };
export type OverviewAnomaly = { metric: string; label: string; current: number; previous: number; change_percent: number; direction: 'up' | 'down' };
export type OverviewContext = { anonymous_events?: number; excluded_events?: number; low_sample?: boolean; minimum_players?: number; identified_players?: number; raw_events?: number };
export type OverviewActive = {
  last_day: string; dau: number; dau_previous: number; avg_dau: number; avg_dau_7: number; avg_dau_30?: number;
  wau: number; mau: number; stickiness: number | null; peak_dau: { players: number; day: string } | null;
};
export type OverviewSummary = {
  events: number; players: number; sessions: number; new_players: number;
  context: OverviewContext; active: OverviewActive; days: OverviewDay[];
  breakdowns: Partial<Record<'environment' | 'app_version' | 'build' | 'country' | 'platform', OverviewBreakdownRow[]>>;
  languages: OverviewLanguageRow[];
  playtime: { sessions: number; players: number; play_seconds: number };
  top_events: OverviewTopEvent[]; anomalies: OverviewAnomaly[];
};

/** GET insights/retention: players by the day of their first session start, and who started one again N days later. */
export type RetentionShare = { players: number; cohort_players: number; percent: number | null };
export type RetentionCohort = { day: string; players: number; low_sample: boolean; retained: Record<string, { players: number; percent: number } | null> };
export type RetentionResult = {
  days: number[]; cohorts: RetentionCohort[]; aggregate: Record<string, RetentionShare>;
  context: { identified_players: number; anonymous_events: number; minimum_players: number; low_sample: boolean; latest_complete_day: string; mapped_event_names: string[] };
};

/* ─── NutBot (the assistant; see src/pages/nutbot) ─── */
/** One effort (thought level) a model offers, as the agent names it. */
export type NutBotEffort = { value: string; name: string };
/** One agent: only the models it reported for the signed-in account (minus hidden ones) and each model's effort levels. */
export type NutBotHarness = { id: string; label: string; available: boolean; reason: string; default_model: string | null; cheap_model: string | null; models: string[]; efforts?: Record<string, NutBotEffort[]>; models_from: 'agent' | 'settings'; probe_error: string };
/** GET /v1/nutbot */
export type NutBotInfo = { enabled: boolean; default: string | null; harnesses: NutBotHarness[]; daily_limit: number; warn_percent: number; skills?: NutBotSkill[] };
/** GET /v1/nutbot/limits: each signed-in agent's allowance windows, best effort. */
export type NutBotWindow = { name: string; used_percent: number | null; resets_at: string | null; minutes: number | null };
export type NutBotLimits = { agents: Record<string, { windows: NutBotWindow[]; checked_at: string | null; error: string }>; warn_percent: number };
/** GET /v1/nutbot/usage: the ledger, per day and agent. */
export type NutBotUsageRow = { day: string; harness: string; model: string; answers: number; input_tokens: number; output_tokens: number; cache_read_tokens: number; cost_usd: number; seconds: number };
export type NutBotUsageReport = { days: number; rows: NutBotUsageRow[]; people: Array<{ email: string; answers: number; tokens: number; cost_usd: number; chats: number }> };
export type NutBotFunnelStep = { event: string; param?: string; op?: string; value?: string; label?: string };
export type NutBotFunnel = { steps: NutBotFunnelStep[]; scope?: string; window_hours?: number | null };
/** A "show_in_dashboard" shortcut the assistant adds to its answer. */
export type NutBotAction = { type: 'action'; action: 'open'; page: string; title: string; game_id: string; player?: string; start?: string; end?: string; show_journeys?: boolean; funnel?: NutBotFunnel };
/** Something NutBot built for a page (rules, a funnel, a highlight, a levels view) or a report to keep: a card the person applies. */
export type NutBotProposal = { type: 'proposal'; kind: 'players' | 'funnel' | 'highlight' | 'levels' | 'groups' | 'report'; title: string; why: string; game_id: string; payload: Record<string, unknown>; plain: string[] };
export type NutBotUsage = { type: 'usage'; input_tokens?: number | null; output_tokens?: number | null; cache_read_tokens?: number | null; cache_write_tokens?: number | null; cost_usd?: number | null };
/** One line of the newline-delimited JSON the chat endpoint streams back. */
export type NutBotEvent =
  | { type: 'chat'; id: string; title: string; harness: string }
  | { type: 'text'; text: string }
  | { type: 'tool'; id: string; name: string }
  | { type: 'tool_result'; id?: string; ok?: boolean }
  | { type: 'context'; used: number | null; size: number | null; cost_usd?: number | null }
  | { type: 'notice'; text: string }
  | NutBotAction
  | NutBotProposal
  | NutBotUsage
  | { type: 'error'; message: string }
  | { type: 'done'; seconds: number; resumed?: boolean; stop_reason?: string };
export type NutBotTool = { id?: string; name: string; label: string; done: boolean; status?: 'running' | 'done' | 'error'; ms?: number; started?: number };
/** A slash command: a prepared set of instructions (nutbot_skills/*.md). */
export type NutBotSkill = { name: string; summary: string; args: string };
export type NutBotHeadline = { title: string; value: string; sub: string };
/** A saved finding; `body` only comes with the single read. */
export type NutBotReportRow = { id: string; game_id: string; email: string; title: string; headline: NutBotHeadline | null; pinned: boolean; chat_id: string | null; created_at: string; updated_at: string; body?: string };
/** A chat as the server lists it. */
export type NutBotChatRow = { id: string; game_id: string; email: string; title: string; harness: string; model: string; agent_session: string; created_at: string; updated_at: string; deleted: boolean; messages: number };
/** The server's stored messages (GET /v1/games/{id}/nutbot/chats/{chat}); the trace adds input/output per tool. */
export type NutBotStoredTool = { tool: string; ok?: boolean; ms?: number; denied?: boolean; input?: string | null; output?: string | null };
export type NutBotStoredAssistant = { id: number; role: 'assistant'; text: string; tools: NutBotStoredTool[]; actions: Array<NutBotAction | NutBotProposal>; scope: string; error: string; seconds: number | null; harness: string; model: string; usage: { input_tokens: number | null; output_tokens: number | null; cache_read_tokens: number | null; cache_write_tokens: number | null; cost_usd: number | null }; context: { used: number | null; size: number | null }; created_at: string };
export type NutBotStoredMessage = { id: number; role: 'user'; text: string } | NutBotStoredAssistant;
export type NutBotChatRead = { chat: NutBotChatRow; messages: NutBotStoredMessage[] };
export type NutBotPrefs = { harness?: string; models?: Record<string, string>; efforts?: Record<string, string> };
/** The page context sent with every message (what the "Looking at" chips say). */
export type NutBotContext = { page?: string; range?: { from: string; to: string }; hide_test: boolean; filters: { environments: string[]; app_versions: string[]; builds: string[]; countries: string[]; platforms: string[] }; player?: string; level?: { level: number; group?: string; last_action?: string }; funnel?: NutBotFunnel };

/* ─── Players: the event catalog, event rules and the player list ─── */
export type CatalogParam = { key: string; count: number; values: string[] };
export type CatalogEvent = { name: string; count: number; params: CatalogParam[] };
export type Catalog = { events: CatalogEvent[] };

/** What a Players column works out per player; value_* show a parameter's value on their latest / first / most common matching event (models.py MetricAgg). */
export type MetricAgg = 'count' | 'max' | 'min' | 'sum' | 'first' | 'last' | 'value_last' | 'value_first' | 'value_common';
/** One more parameter test on a rule's event, ANDed with its first one (models.py RuleTest). */
export type RuleTest = { param: string; op: string; value: string };
/** "An event, optionally with a parameter test", plus whatever a page adds (`does`, `min_times`, `agg`, `of`…). */
export type EventRule = {
  event: string; param: string; op: string; value: string;
  does?: 'did' | 'didnt'; min_times?: number; agg?: MetricAgg; of?: string; label?: string; tests?: RuleTest[];
};
export type PlayerCondition = EventRule & { does: 'did' | 'didnt'; min_times: number };
export type PlayerMetric = EventRule & { agg: MetricAgg };
export type PlayerRulesBody = { conditions: PlayerCondition[]; metrics: PlayerMetric[] };

export type PlayerRow = {
  player: string; events: number; sessions: number;
  avg_session_seconds: number | null; total_play_seconds: number | null;
  first_seen: string; last_seen: string;
  platform: string | null; app_version: string | null; country: string | null; environment: string | null;
  has_user_id: number | boolean; metrics: Array<number | string | null>;
  /** The highest LEVEL_NUMBER their events name, and the last event they sent (the AVN events standard's STATE and LEVEL_NUMBER). */
  highest_level?: number | null; last_event?: { name: string; state: string | null; level: number | null } | null;
  /** Campaign, install day, ad revenue so far and, when the cost service knows it, cost and paid-back share. */
  value?: { source?: string | null; campaign: string | null; install_day: string | null; earned: number; cost: number | null; paid_back: number | null } | null;
};
export type PlayersResult = { total: number; players: PlayerRow[]; context?: { anonymous_events?: number } };

/* ─── Levels (/insights/levels and /insights/levels/players) ─── */
export type LevelTransition = {
  available: boolean; next_level: number; drop_percent: number | null; total_drop: number; net_change: number | null;
  left: number; finished_stopped: number; kept_going: number; straight_on: number; came_back_later: number; unknown_progress: number;
  /** Players who failed the level at least once, split by whether they then left (without passing or going on) or kept playing. */
  failed: number; failed_left: number; failed_kept_playing: number; fail_drop_percent: number | null;
};
export type LevelRow = {
  level: number; started: number; completed: number; completion: number | null; tries_per_player: number | null;
  fails: number; restarts: number; median_seconds: number | null; low_sample: boolean; transition: LevelTransition | null;
};
/** Set when a long game's rarely reached levels are grouped: levels above `above` come in ranges of `width`. */
export type LevelGrouping = { above: number; width: number };
/** `to` is set on a range of levels (`level` is its first): its numbers count the players who started any level in it. */
export type LevelOverview = Pick<LevelRow, 'level' | 'started' | 'completed' | 'completion' | 'median_seconds' | 'low_sample'> & {
  to?: number;
  transition: Pick<LevelTransition, 'available' | 'drop_percent' | 'total_drop' | 'fail_drop_percent' | 'failed_left'> | null;
};
export type LevelHighlights = Record<'largestDrop' | 'failQuit' | 'hardest' | 'slowest', LevelOverview | null | undefined>;
export type LevelChart = { levels: LevelOverview[]; grouped?: LevelGrouping };
export type LevelsResult = {
  levels: LevelRow[];
  context: { anonymous_events: number; minimum_players: number; low_sample_levels: number; scope?: string };
  total?: number;
  offset?: number;
  highlights?: LevelHighlights;
  drops?: [percent: number, levels: number][];
  neighbors?: { previous: number | null; next: number | null } | null;
};
/** What happened on a level (ads shown, powerups used, fail reasons) and what the players who met it did next. */
export type LevelThing = { players: number; times: number; dropped: number; left_session: number; right_after: number };
export type LevelFeatureKind = 'ads' | 'ad_placement' | 'powerups' | 'fails';
export type LevelFeatureRow = {
  level: number; to?: number; started: number; dropped: number; left_session: number; drop_available: boolean; low_sample: boolean;
  things: Partial<Record<LevelFeatureKind, Record<string, LevelThing>>>;
};
export type LevelFeatures = { levels: LevelFeatureRow[]; kinds: Partial<Record<LevelFeatureKind, string[]>>; context: { minimum_players: number; scope?: string; grouped?: LevelGrouping } };
/** /insights/levels/features?shape=columns: the same numbers, level fields as columns and each value's counts as [level index, players, times, dropped, left_session, right_after]. */
export type LevelFeatureColumns = {
  columns: { level: number[]; started: number[]; dropped: number[]; left_session: number[]; drop_available: boolean[]; low_sample: boolean[]; to?: Array<number | null> };
  things: Partial<Record<LevelFeatureKind, Record<string, Array<[number, number, number, number, number, number]>>>>;
  kinds: LevelFeatures['kinds']; context: LevelFeatures['context'];
};
export type LevelLastEvent = { text: string; gap: number | null; after: string | null; after_level: number | null };
export type LevelPlayer = {
  player: string; tries: number; fails: number; completed: boolean; exit_at: string; exit_event: string;
  last_action: string | null; next_action: string | null; last_event: LevelLastEvent | null;
  session_seconds: number; last_seen: string; came_back: boolean; app_version: string | null;
  ending_known: boolean; prev_exit_reason?: string | null; prev_exit_ad?: string | null;
  away_seconds?: number | null; passed?: boolean; reached_next?: boolean;
};
export type LevelLastAction = { text: string; players: number };
/** The endings of a group counted by cause (all the endings around one kind of ad together), each with how it ended. */
export type LevelEnding = { key: string; label: string; players: number };
export type LevelCause = { key: string; label: string; players: number; left: number; endings: LevelEnding[] };
export type LevelPlayersResult = {
  level: number; group: string; counts: Record<string, number>; last_actions: LevelLastAction[]; causes?: LevelCause[]; no_ending?: number;
  total: number; offset: number; players: LevelPlayer[];
};

/* ─── One player: the story summary, the raw timeline pages, device lookup, saved highlight rules ─── */
export type PlayerProfile = { session_number?: number; device_model?: string; device_type?: string; os_version?: string; language?: string; timezone_offset_minutes?: number | string; screen_width?: number; screen_height?: number; [key: string]: unknown };
export type PlayerInfo = { user_id?: string | null; device_id?: string | null; platform?: string | null; country?: string | null; app_version?: string | null; build?: string | null; environment?: string | null; updated_at?: string | null; properties?: PlayerProfile | null; snapshots?: { device?: GameSnapshot } | null };
/** The game's latest DEVICE_ANALYSIS Snapshot (AVN events standard), STATE removed. */
export type GameSnapshot = { at: string; values: Record<string, unknown> };
export type PlayerStory = { sessions: number; events: number; first_seen?: string | null; last_seen?: string | null; total_play_seconds?: number | null; average_session_seconds?: number | null; highest_level?: number | null; info?: PlayerInfo | null };
export type JourneyEvent = { event_id: string; name: string; session_id: string; client_ts: string; level?: number | null; params: Record<string, unknown> };
export type SessionSummary = {
  started_at: string; last_event_at: string; status: 'open' | 'closed'; closed_by: 'client' | 'server' | null; end_reason: string | null; in_progress: boolean;
  seconds: number; away_seconds: number; trips: number; timeout_seconds: number; measured_old_way: boolean;
};
export type JourneyPage = { events: JourneyEvent[]; truncated: boolean; snapshot: number | string | null; sessions?: Record<string, SessionSummary>; archive_note?: string };
export type SessionBar = { label: string; sessions: number };
export type SessionDay = { day: string; sessions: number; average_seconds: number | null; median_seconds: number | null };
export type SessionQuality = {
  platform: string; app_version: string; sessions: number; closed: number; client: number; inferred: number; client_percent: number | null; inferred_percent: number | null;
  median_end_delay: number | null; events: number | null; duplicate_percent: number | null; rejected: number | null;
};
export type SessionReport = {
  sessions: number; players: number; closed: number; in_progress: number; waiting: number; average_seconds: number | null; median_seconds: number | null;
  play_seconds: number; away_seconds: number; ad_away_seconds: number; old_way: number; ends: Record<string, number>; days: SessionDay[]; changing_from: string;
  measure_change: { version: string; day: string } | null; lengths: SessionBar[]; trips: SessionBar[]; aways: SessionBar[]; leaves: Array<{ cause: string; trips: number }>;
  previous_runs: { total: number; formats: string[]; rows: Array<{ reason: string; importance: string | null; launches: number; ads: Record<string, number> }> };
  ingest_counts_available: boolean; quality: SessionQuality[]; delivery: Array<{ delivery: string; events: number; median_end_delay: number | null }>;
};
export type DeviceSpecs = { requested_model: string; matched_device?: string | null; note?: string | null; source_url: string; specs?: Record<string, string> | null };
export type SavedHighlight = { id: string; name: string; color: string; conditions: ConditionGroup };

/* ─── Funnels and journeys (insights/funnel, insights/funnels, insights/journeys) ─── */
export type FunnelOp = 'eq' | 'ne' | 'gt' | 'gte' | 'lt' | 'lte' | 'contains' | 'exists';
export type FunnelStep = { event: string; param: string; op: string; value: string; label: string; naming?: boolean };
export type FunnelScope = 'player' | 'session';
export type FunnelDefinition = { steps: FunnelStep[]; scope: FunnelScope; window_hours: number | null };
export type SavedFunnel = FunnelDefinition & { id: string; name: string; updated_at?: string };
/** The funnel being edited: a saved one (id) or a new one; remembered per game in this browser. */
export type FunnelDraft = FunnelDefinition & { id: string | null; name: string };
export type Times = { count: number; median: number; average: number; min: number; max: number; p90: number } | null;
export type FunnelResultRow = FunnelStep & {
  players: number; of_first: number; of_previous: number; time_from_previous: Times;
  dropped: number; dropped_sample: Array<{ player: string; last_seen: string }>;
};
export type FunnelContext = { identified_players: number; anonymous_events: number; minimum_players: number; low_sample: boolean };
export type FunnelResult = {
  steps: FunnelResultRow[]; time_to_complete: Times;
  breakdown: 'environment' | 'app_version' | 'build' | 'country' | 'platform' | null;
  segments: Array<{ value: string; players: number[] }>; segments_total: number; context: FunnelContext;
};
export type JourneyStatus = 'reached' | 'stopped' | 'continued';
export type JourneyItem = { steps: string[]; status: JourneyStatus; players: number; percent: number };
export type JourneyExit = { label: string; players: number; percent: number; percent_of_stopped: number };
export type JourneysResult = { started: number; reached: number; stopped: number; continued: number; distinct: number; journeys: JourneyItem[]; exits: JourneyExit[] };
export type JourneyPlayer = { player: string; status: JourneyStatus; last_seen: string; line: string };
export type JourneyPlayersResult = { total: number; players: JourneyPlayer[] };

/* ─── Event dictionary (/insights/events, /dictionary) ─── */
/** One mapping rule: the event counts as `action` (a concept) when the rule matches. */
export type MappingRule = { action: string; param: string; op: string; value: string; number_param: string; app_version: string };
export type EventDefinition = { description: string; params: Record<string, string>; labels: string; hidden: boolean; canonical: MappingRule[] };
export type EventEver = { events: number; players: number; first_seen: string; last_seen: string };
export type DictionaryEvent = {
  name: string;
  definition: EventDefinition;
  described: boolean;
  defined: boolean;
  sdk: boolean;
  status: 'active' | 'stale' | 'never' | string;
  ever: EventEver | null;
  range: { events: number; players: number };
  series: number[];
  params_seen: number;
  params_missing: string[];
  type_conflicts: string[];
  similar: string[];
};
export type DictionarySummary = {
  received_total: number; event_types: number; database_bytes: number; stale: number; never_received: number;
  described: number; events: number; needs_description: number; with_missing_params: number; mapped: number; hidden: number;
};
export type DictionaryData = { events: DictionaryEvent[]; summary: DictionarySummary; stale_days: number };
export type EventParamValue = { value: string; count: number };
export type EventParamSeen = { key: string; types: string[]; count: number; values: EventParamValue[]; distinct: number };
export type EventDetail = {
  params: EventParamSeen[];
  days: DayCount[];
  missing_in_newest: boolean;
  newest_version: string | null;
  versions: Array<{ version: string; events: number; players: number; last_seen: string }>;
  environments: Array<{ value: string; events: number; players: number }>;
  countries: Array<{ value: string; events: number; players: number }>;
  samples: Array<{ client_ts: string; version: string | null; environment: string | null; params: Record<string, unknown> }>;
};
export type EventActivityResult = {
  events: number; players: number; per_matching_player: number; per_active_player: number;
  identified_events: number; active_players: number; anonymous_events: number; days: DayCount[];
};

/* ─── Mappings (/mappings) ─── */
export type LevelSpan = { min: number; max: number };
export type MappingSource = { event: string; via: 'mapped' | 'auto' | string; rule: MappingRule; events: number; players: number; levels: LevelSpan | null };
export type MappingConcept = { key: string; label: string; status: 'mapped' | 'auto' | 'missing' | string; used_by: string[]; needs: boolean; sources: MappingSource[]; silent_rules: Array<{ event: string; rule: MappingRule }> };
export type MappingEvent = { name: string; events: number; defined: boolean; params: Array<{ key: string; examples: string[] }>; suggestions: MappingRule[] };
export type MappingsData = { concepts: MappingConcept[]; events: MappingEvent[]; definitions: Record<string, MappingRule[]>; versions: string[]; conflicts: Array<{ event: string; events: number }>; other: Array<{ event: string; rule: MappingRule }> };
export type MappingPreview = { events: number; scanned: number; players: number; with_level_number: number; levels: LevelSpan; conflicting_events: number; sample: unknown };

/* ─── Dictionary import (/dictionary/import) ─── */
export type ImportOptions = {
  mode: string; fields: string[];
  scope: { events: string; names: string[]; prefixes: string[]; seen_within_days: number | null; include_not_yet_received: boolean; include_hidden: boolean };
  style: { language: string; tone: string; max_description_chars: number; game_context: string; param_values: boolean };
  code: { include_paths: string[]; exclude_paths: string[]; call_patterns: string[] };
  min_confidence: string; require_source: boolean; status: string; max_overwrites: number; near_duplicates: string; type_conflicts: string;
};
export type ImportPrepared = { file: { events: Record<string, unknown> } & Record<string, unknown>; prompt: string };
export type ImportChange = { name: string; field: string; before: string; after: string; kind: 'fill' | 'overwrite_draft' | 'overwrite' | string };
export type ImportFlag = { flag: string; similar?: string[]; field?: string; types?: string[]; code?: string; observed?: string[] };
export type ImportEntry = { name: string; origin?: string; status?: string; changes: ImportChange[]; rejected: Array<{ field: string; reason: string }>; skipped: Array<{ field: string; reason: string }>; flags: ImportFlag[] };
export type ImportPreview = {
  events: ImportEntry[]; options: ImportOptions; blocked?: string | null; unresolved: Array<{ source: string; note: string }>; not_found_in_code: string[];
  summary: { skipped: number; flags: number; fields_changed?: number };
  /** The dry run with an `exclude` list also returns the flat list it would apply and a token to apply exactly that. */
  changes?: ImportChange[]; preview?: unknown;
};
export type ImportResult = { summary: { fields_changed: number } };
export type ImportHistoryItem = { id: string; created_at: string; actor: string; summary: { fields_changed: number }; options: { mode: string; status: string }; undone_at?: string | null };
export type ImportUndoResult = { reverted: number; kept: string[] };

/* ─── The AVN events standard: one Markdown file per workspace ─── */
export type StandardEvent = { name: string; states: string[] };
export type WorkspaceStandard = { version: number | null; builtin_version: number | null; source: 'builtin' | 'uploaded'; uploaded_at: string | null; uploaded_by: string | null; events: StandardEvent[]; prompt: string };
export type GameStandard = { game_version: number | null; workspace_version: number | null; outdated: boolean };

/* ─── One player's summary (insights/player-summary): ads, levels, coins, powerups and habits over their whole history ─── */
export type SummaryAdFormat = { shown: number; closed: number; failed: number; load_failed?: number; rewarded: number; revenue?: number; placements: Record<string, number>; reasons: Record<string, number> };
export type SummaryAdFailure = { at: string; format: string; kind: 'show' | 'load'; placement: string | null; reason: string; level: number | null };
export type SummaryCost = { state: 'ok' | 'organic' | 'no_record' | 'updated' | 'no_cost' | 'off' | 'no_app_id' | 'not_allowed' | 'failed'; campaign?: string; install_day?: string; cost?: number; earned?: number; paid_back_share?: number; paid_back_day?: number | null };
export type PlayerSummaryData = {
  player: string; events_counted: number; partial: boolean; first_seen: string | null; last_seen: string | null;
  sessions: { count: number; active_days: number; per_day: Array<[string, number]> };
  ads: { formats: Record<string, SummaryAdFormat>; shown: number; failed: number; load_failed?: number; revenue?: number; average_seconds_on_screen: number | null; networks?: Record<string, { shown: number; revenue: number }>; failures?: SummaryAdFailure[]; failures_total?: number };
  money?: { total: number; per_day: Array<[string, number]> };
  install?: { first_open: string | null; attributed: boolean; media_source?: string | null; campaign?: string | null; channel?: string | null };
  cost?: SummaryCost;
  levels: {
    cleared: number; highest: number | null; clears: number; fails: number; left: number; first_try_clears: number;
    average_seconds: number | null; median_seconds: number | null; fastest_seconds: number | null; slowest_seconds: number | null; average_moves: number | null;
    restarts: number; revives: number; pace: Array<[number, number]>; hardest: Array<{ level: number; bad_attempts: number; cleared: boolean }>;
  };
  economy: {
    balances: Record<string, number>; balance_history: Array<[string, number]>; earned: Record<string, number>; spent: Record<string, number>;
    inventory: Record<string, number>; flags: Record<string, number>; save_level: number | null;
  };
  powerups: { used: Record<string, number>; obtained: Array<{ powerup: string; source: string; count: number }> };
  settings?: { opened: number; switches: Record<string, string>; taps: Record<string, number>; changes: Array<{ at: string; action: string; level: number | null }>; changes_total: number; remote_config: Record<string, string | number | boolean> };
  config_fetch?: { launches: number; sources: Record<string, number>; failed: number; failure_reasons: Record<string, number>; rejected_values: number; config_version: number | null; median_ms: number | null; last_at: string | null; recent: Array<{ at: string; result: string; version?: number | null; ms?: number | null; reason?: string }> };
  screens: Record<string, number>; background: Record<string, number>; tutorials: { shown: number; completed: number }; shop_taps: number; levels_ended_by_kill: number;
};

/* ─── The sidebar's ingest meter (health/live): what is arriving at one game right now ─── */
export type IngestMeterData = {
  now: string; last_event_at: string | null; recent_minutes: number; recent_events: number; per_minute: number; players_now: number;
  events_24h: number; hourly: Array<{ hour: string; events: number }>; versions: Array<{ version: string; events: number }>; stored_bytes: number;
};

/* ─── Ads (ads.py) ─── */
export type AdSplit = { impressions: number; revenue: number; ecpm: number | null };
export type AdRevenueGroup = { value: string | null; impressions: number; revenue: number; ecpm: number | null; players: number; share_of_full_screen_revenue: number | null; split?: Record<string, AdSplit> };
export type AdRevenue = {
  available: boolean; note?: string;
  full_screen: { impressions: number; revenue: number; ecpm: number | null; players_paid_for: number };
  banner: { impressions: number; revenue: number; ecpm: number | null };
  total_revenue: number; active_players: number; revenue_per_active_player: number | null; arpdau: number | null;
  ads_shown: number; ads_shown_with_revenue_reported: number; share_of_shows_with_revenue: number | null;
  group_by: string; groups: AdRevenueGroup[]; then_by?: string; then_values?: string[];
};
/** ad_report.py: every ad state per format, every failure, and one failure in detail (a game or one player). */
export type AdStateRow = {
  format: string; load_sent: number; loaded: number; load_failed: number; asked: number; blocked: number; show_failed: number;
  displayed: number; creative: number; shown: number; paid: number; revenue: number; players: number;
};
export type AdStates = { available: boolean; note?: string; formats: AdStateRow[]; total: { players: number; asked: number; shown: number; revenue: number; shown_share: number | null } };
export type AdFailureKind = 'load_failed' | 'show_failed' | 'blocked';
export type AdFailureRow = { format: string; kind: AdFailureKind; reason: string; times: number; players: number; late: number; first_seen: string; last_seen: string };
export type AdFailures = { available: boolean; rows: AdFailureRow[]; late_baseline: number | null };
export type AdCount = { value: string | null; times: number; players: number };
export type AdFailureDetail = {
  available: boolean; note?: string; format: string; kind: AdFailureKind; reason: string; times: number; players: number; late: number; late_share: number | null;
  late_baseline: number | null; late_after_seconds: number; first_seen: string; last_seen: string; load_seconds: number | null;
  level_low: number | null; level_high: number | null; level_median: number | null;
  when: { unit: 'hour' | 'day'; points: Array<{ at: string; times: number }> };
  ad_units: AdCount[]; countries: AdCount[]; versions: AdCount[]; placements: AdCount[]; top_players: AdCount[];
  latest: Array<{ client_ts: string; player: string; country: string | null; level: number | null; app_version: string | null; ad_unit: string | null; sent_after_seconds: number | null }>;
};
export type AdServingGroup = {
  value: string | null; wanted: number; shown: number; shown_share: number | null; blocked: number; blocked_by: Record<string, number>;
  failed: number; failed_by: Record<string, number>; closed: number; with_revenue: number; reward_given_share: number | null; average_seconds_on_screen: number | null;
};
export type AdServing = { available: boolean; note?: string; groups: AdServingGroup[]; pacing?: { sessions: number; ads_shown_per_session: number | null; median_seconds_between_interstitials: number | null } };
export type AdHealthGroup = { value: string | null; players: number; loaded: number; load_failed: number; load_success_rate: number | null; not_ready: number; show_calls: number; show_calls_failed: number; impressions: number };
export type AdHealth = { available: boolean; note?: string; groups?: AdHealthGroup[]; last_load_errors?: Array<{ error: string; format: string; snapshots: number; players: number }> };
export type AdDelivery = {
  available: boolean; serving: AdServing; health: AdHealth;
  load_times: Record<string, { loads: number; median_ms: number; p90_ms: number }>; load_times_sent: boolean;
  load_failures: Array<{ format: string; error: string; loads: number; players: number }>;
};
export type AdPlacements = { serving: AdServing; revenue: AdRevenue };
export type AdCreatives = {
  available: boolean; note?: string; shown_with_creative?: number; creatives?: number; creatives_judged?: number; minimum_shows?: number; usual_share?: number | null;
  rows?: Array<{ creative: string; network: string | null; format: string | null; shown: number; players: number; left_after: number; left_share: number | null }>;
};

/* ─── Acquisition (acquisition_report.py, costs.py) ─── */
export type ReturnGoal = { day: number; percent: number };
export type ReturnGoals = { game: ReturnGoal[]; campaigns: Record<string, ReturnGoal[]> };
export type CostState = { state: 'off' | 'no_app_id' | 'not_allowed' | 'ok' | 'failed'; app_id?: string; fetched_at?: string; detail?: string; not_final_from?: string | null };
export type ValueByDay = Record<string, { players: number; per_player: number | null }>;
export type Payback = { state: 'ok' | 'thin' | 'none'; break_even_day: number | null; predicted: Record<string, number>; based_on_day: number | null; players: number; paid_back_by: number | null; summary: string };
export type AcquisitionRow = {
  /** A campaign row's media source; a media-source row's campaigns. */
  value: string; installs: number; paid?: boolean; payback?: Payback; source?: string; campaigns?: AcquisitionRow[];
  retention: Record<string, { players: number; rate: number | null }>;
  value_per_install: ValueByDay;
  cost: number | null; service_installs: number | null; sdk_installs: number | null; cost_per_install: number | null; seen_share: number | null; seen_share_all: number | null;
  return: Record<string, number | null>;
};
export type AcquisitionReport = {
  available: boolean; note?: string; group_by: string; installs: number; updated_players_left_out: number; last_day: string;
  cost: CostState; goals: ReturnGoals; first_sdk_version: string; all_paid: AcquisitionRow; rows: AcquisitionRow[];
};
export type CohortDay = { day: string; installs: number; retention?: Record<string, { players: number; rate: number | null }>; value_per_install: ValueByDay; cost: number | null; service_installs: number | null; sdk_installs: number | null; cost_per_install: number | null; seen_share: number | null; seen_share_all: number | null; return: Record<string, number | null>; final: boolean };
export type AcquisitionCohorts = {
  available: boolean; note?: string; campaign: string; source?: string | null; campaigns: Array<{ source: string; campaign: string }>; sources: string[]; last_day: string; cost: CostState;
  goals: ReturnGoal[]; first_sdk_version: string; game_goals: ReturnGoal[]; has_own_goals: boolean;
  days: CohortDay[]; by_calendar_day: Array<{ day: string; revenue: number; cost: number | null }>;
};
export type CostSettings = { app_id: string; typed_app_id: string; default_app_id: string; goals: ReturnGoals; first_sdk_version: string; configured: boolean };

export type LevelOutlierReason = { metric: 'fail_rate' | 'stop_share'; count: number; value: number; expected: number; excess: number; words: string; short: string };
export type LevelOutlier = { level: number; attempts: number; players: number; fail_rate: number | null; stop_share: number | null; reasons: LevelOutlierReason[] };
export type LevelDifficulty = { available: true; summary: string; levels_judged: number; min_attempts: number; levels: LevelOutlier[] } | { available: false; note: string };

export type PerformanceDimension = 'country' | 'device_tier' | 'ram_band' | 'os_version' | 'device_model';
export type PerformanceFlag = { measure: 'bad_exits' | 'ad_failures'; rate: number; rest: number; count: number; total: number; words: string };
export type PerformanceRow = {
  value: string; players: number; launches: number; exit_total: number; exit_bad: number; bad_exit_rate: number | null;
  ad_total: number; ad_bad: number; ad_failure_rate: number | null; flags: PerformanceFlag[];
};
export type PerformanceBlock = { label: string; available: boolean; unknown_players: number; groups: number; rows: PerformanceRow[] };
export type PerformanceFinding = PerformanceFlag & { dimension: PerformanceDimension; label: string; value: string; players: number; same_as: string[] };
export type PerformanceReport =
  | { available: true; summary: string; min_sample: number; everyone: { players: number; launches: number; exit_total: number; exit_bad: number; ad_total: number; ad_bad: number }; findings: PerformanceFinding[]; dimensions: Record<PerformanceDimension, PerformanceBlock> }
  | { available: false; note: string };


/* ─── Connect requests: games the Unity plugin asked for (admin) ─── */
export type ConnectPlatform = { platform: string; game_id: string; bundle_id: string; name: string; approval: string; events: number };
export type ConnectRequest = {
  id: string;
  status: 'pending' | 'approved' | 'denied';
  created_at: string;
  decided_at: string | null;
  decided_by: string;
  decided_via: string;
  name: string;
  company_name: string;
  requester: { name: string; email: string; machine: string; from: string };
  versions: { app: string; unity: string; plugin: string; sdk: string };
  workspace_id: string | null;
  workspace: string | null;
  platforms: ConnectPlatform[];
  events: number;
  icon_version: string | null;
};
export type ConnectToken = { active: boolean; prefix: string | null; created_at: string | null; created_by: string | null; earlier: number; has_text: boolean };
export type ConnectState = { token: ConnectToken; endpoint: string | null; push: { ntfy: boolean; actions: boolean; open_link: boolean }; requests: ConnectRequest[] };
