// Pure helpers for the Config, Audiences and Tests pages: metric names and figures, value parsing for
// variables, the wording of config changes, targeting and audience rules, and grouping tests by what
// they need next. No React here, so model.test.ts covers it.
import { countryName } from '@/lib/format';
import type { EventRule } from '@/lib/types';
import type {
  AudienceRules, AuditRow, ConfigChange, Decision, EventCondition, Experiment, ExperimentDefinition, MetricName,
  NumberRange, ResultState, Targeting, TestStatus, VarType, Variable,
} from './types';

/* ─── metrics ─── */
type MetricKind = 'rate' | 'money' | 'mean';
export const METRICS: Record<MetricName, { label: string; kind: MetricKind; lower?: boolean }> = {
  retention_d1: { label: 'Day-1 retention', kind: 'rate' },
  retention_d3: { label: 'Day-3 retention', kind: 'rate' },
  retention_d7: { label: 'Day-7 retention', kind: 'rate' },
  retention_d14: { label: 'Day-14 retention', kind: 'rate' },
  revenue_d1: { label: 'Revenue per player by day 1', kind: 'money' },
  revenue_d3: { label: 'Revenue per player by day 3', kind: 'money' },
  revenue_d7: { label: 'Revenue per player by day 7', kind: 'money' },
  revenue_d14: { label: 'Revenue per player by day 14', kind: 'money' },
  payer_d7: { label: 'Payers by day 7', kind: 'rate' },
  ads_per_day: { label: 'Ads per active day', kind: 'mean' },
  sessions_per_day: { label: 'Sessions per active day', kind: 'mean' },
  active_days_d7: { label: 'Days played in week 1', kind: 'mean' },
  level_reached: { label: 'Highest level completed', kind: 'mean' },
  bad_exit_rate: { label: 'Bad exits', kind: 'rate', lower: true },
  config_failure_rate: { label: 'Config fetch failures', kind: 'rate', lower: true },
};
export const METRIC_NAMES = Object.keys(METRICS) as MetricName[];
/** Metrics a test can aim at (the health ones are safety checks only). */
export const GOAL_METRICS = METRIC_NAMES.filter((name) => !METRICS[name].lower);
const METRIC_GROUPS: Record<MetricName, string> = {
  retention_d1: 'Retention', retention_d3: 'Retention', retention_d7: 'Retention', retention_d14: 'Retention',
  revenue_d1: 'Revenue', revenue_d3: 'Revenue', revenue_d7: 'Revenue', revenue_d14: 'Revenue', payer_d7: 'Revenue',
  ads_per_day: 'Engagement', sessions_per_day: 'Engagement', active_days_d7: 'Engagement', level_reached: 'Engagement',
  bad_exit_rate: 'Quality', config_failure_rate: 'Quality',
};
/** How a long measure list is grouped in a picker: by what it measures, not by first letter. */
export const metricGroup = (item: { value: string }): string => METRIC_GROUPS[item.value as MetricName] ?? 'No measure';
export const isMetric = (name: string): name is MetricName => name in METRICS;
export const metricLabel = (name: string): string => (isMetric(name) ? METRICS[name].label : name);
const kindOf = (name: string): MetricKind => (isMetric(name) ? METRICS[name].kind : 'mean');

const MINUS = '−';
const signed = (value: number, digits: number): string => `${value < 0 ? MINUS : '+'}${Math.abs(value).toFixed(digits)}`;

/** A metric's value in its unit: 35.2%, $0.021, 3.4. */
export function formatMetric(name: string, value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const kind = kindOf(name);
  if (kind === 'rate') return `${(value * 100).toFixed(1)}%`;
  if (kind === 'money') return `$${value.toFixed(3)}`;
  return value.toFixed(1);
}

/** A goal's figure with what it is a share of: "35.2% of players" (other kinds as they are). */
export const figureText = (name: string, value: number | null | undefined): string => {
  const text = formatMetric(name, value);
  return kindOf(name) === 'rate' && text !== '—' ? `${text} of players` : text;
};

/** A difference between two values of a metric: +1.2 pts, −$0.004, +0.3. */
export function differenceText(name: string, difference: number | null | undefined): string {
  if (difference == null || !Number.isFinite(difference)) return '—';
  const kind = kindOf(name);
  if (kind === 'rate') return `${signed(difference * 100, 1)} pts`;
  if (kind === 'money') return `${difference < 0 ? MINUS : '+'}$${Math.abs(difference).toFixed(3)}`;
  return signed(difference, 1);
}

/** The 95% range of a difference: −0.3 to +2.7 pts. */
export function rangeText(name: string, low: number, high: number): string {
  const kind = kindOf(name);
  if (kind === 'rate') return `${signed(low * 100, 1)} to ${signed(high * 100, 1)} pts`;
  if (kind === 'money') return `${differenceText(name, low)} to ${differenceText(name, high)}`;
  return `${signed(low, 1)} to ${signed(high, 1)}`;
}

export const chanceText = (chance: number | null | undefined): string => (chance == null ? '—' : `${Math.round(chance * 100)}%`);
/** A relative change (0.11) as +11%. */
export const relativeText = (value: number | null | undefined, digits = 0): string => (value == null || !Number.isFinite(value) ? '—' : `${signed(value * 100, digits)}%`);

/* ─── variable values ─── */
export const TYPE_LABELS: Record<VarType, string> = { int: 'Int', float: 'Float', bool: 'Bool', string: 'String', json: 'JSON' };
/** What a variable is offered as: text with a fixed set of values is an Enum. */
export const typeLabel = (variable: Pick<Variable, 'type' | 'allowed'>): string => (variable.type === 'string' && variable.allowed?.length ? 'Enum' : TYPE_LABELS[variable.type]);

/** A stored value as one line of text. */
export function valueText(value: unknown): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'string') return value === '' ? '(empty text)' : value;
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

/** The text an input starts with for a value. */
export const valueInput = (type: VarType, value: unknown): string => (value === undefined || value === null ? '' : type === 'json' ? JSON.stringify(value, null, 2) : String(value));

export type Parsed = { ok: true; value: unknown } | { ok: false; error: string };

/** What a person typed, as a value of this type (the server checks bounds again). */
export function parseValue(type: VarType, text: string): Parsed {
  const raw = text.trim();
  if (type === 'string') return { ok: true, value: text };
  if (!raw) return { ok: false, error: 'Enter a value.' };
  if (type === 'bool') {
    if (/^(true|yes|on|1)$/i.test(raw)) return { ok: true, value: true };
    if (/^(false|no|off|0)$/i.test(raw)) return { ok: true, value: false };
    return { ok: false, error: 'Use true or false.' };
  }
  if (type === 'json') {
    try {
      const value = JSON.parse(raw) as unknown;
      return value && typeof value === 'object' ? { ok: true, value } : { ok: false, error: 'Use a JSON object or list.' };
    } catch { return { ok: false, error: 'That isn’t valid JSON.' }; }
  }
  const number = Number(raw);
  if (!/^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i.test(raw) || !Number.isFinite(number)) return { ok: false, error: 'Enter a number.' };
  if (type === 'int' && !Number.isInteger(number)) return { ok: false, error: 'Use a whole number.' };
  return { ok: true, value: number };
}

/** Checks a value against a variable's bounds the way the server will, for a message before saving. */
export function boundsError(variable: Pick<Variable, 'type' | 'min' | 'max' | 'allowed'>, value: unknown): string {
  if (typeof value === 'number') {
    if (variable.min != null && value < variable.min) return `Below the minimum ${variable.min}.`;
    if (variable.max != null && value > variable.max) return `Above the maximum ${variable.max}.`;
  }
  if (variable.allowed?.length && ['int', 'float', 'string'].includes(variable.type) && !variable.allowed.some((item) => item === value)) return `Use one of: ${variable.allowed.map(valueText).join(', ')}.`;
  return '';
}

export function boundsText(variable: Pick<Variable, 'min' | 'max' | 'allowed'>): string {
  if (variable.allowed?.length) return `One of ${variable.allowed.map(valueText).join(', ')}`;
  if (variable.min != null && variable.max != null) return `${variable.min} to ${variable.max}`;
  if (variable.min != null) return `${variable.min} or more`;
  if (variable.max != null) return `Up to ${variable.max}`;
  return '—';
}

/** Comma, space or line separated words, trimmed, without repeats. */
export const splitList = (text: string): string[] => [...new Set(text.split(/[\s,;]+/).map((item) => item.trim()).filter(Boolean))];

/** A min/max pair typed as text: null when both are blank. */
export function rangeFrom(min: string, max: string): { range: NumberRange | null; error: string } {
  const read = (text: string) => (text.trim() === '' ? null : Number(text));
  const low = read(min);
  const high = read(max);
  if ((low !== null && !Number.isFinite(low)) || (high !== null && !Number.isFinite(high))) return { range: null, error: 'Use numbers for the range.' };
  if (low !== null && high !== null && low > high) return { range: null, error: 'The minimum is above the maximum.' };
  if (low === null && high === null) return { range: null, error: '' };
  return { range: { ...(low !== null ? { min: low } : {}), ...(high !== null ? { max: high } : {}) }, error: '' };
}

/** The server's reason without the validation library's prefixes. */
export const serverMessage = (message: string): string => message.replace(/^[\s:·]+/, '').replace(/(^|;\s*)(?:[\w ·]*:\s*)?Value error,\s*/g, '$1').trim();

/* ─── what a publish changes ─── */
export function changeWords(change: ConfigChange): string {
  const key = change.key ?? '';
  switch (change.what) {
    case 'variable added': return `New variable ${key} = ${valueText(change.after)}`;
    case 'variable changed': return change.before !== undefined && JSON.stringify(change.before) !== JSON.stringify(change.after)
      ? `${key}: ${valueText(change.before)} → ${valueText(change.after)}`
      : `${key}: ${(change.details ?? []).join(', ') || 'settings'} changed`;
    case 'variable removed': return `${key} removed`;
    case 'override added': return `New override: ${key} = ${valueText(change.after)}`;
    case 'override changed': return JSON.stringify(change.before) === JSON.stringify(change.after) ? `Override for ${key} changed` : `Override for ${key}: ${valueText(change.before)} → ${valueText(change.after)}`;
    case 'override removed': return `Override for ${key} removed`;
    case 'override order changed': return 'Overrides reordered';
    case 'test started': case 'test paused': case 'test resumed': case 'test ended':
      return `${change.name ? `Test “${change.name}”` : 'A test'} ${change.what.slice(5)}`;
    case 'test finishing': return `${change.name ? `Test “${change.name}”` : 'A test'} stopped taking new players`;
    case 'test weights changed': return `${change.name ? `Test “${change.name}”` : 'A test'}: player split changed`;
    default: return [change.what, key].filter(Boolean).join(' ');
  }
}

/** Countries by name, the first three and how many more. */
const countryWords = (codes: string[]): string => {
  const names = codes.slice(0, 3).map(countryName).join(', ');
  return codes.length > 3 ? `${names} +${codes.length - 3}` : names;
};

const PLATFORM_WORDS: Record<string, string> = { android: 'Android', ios: 'iOS' };
const platformWord = (value: string): string => PLATFORM_WORDS[value.toLowerCase()] ?? value;

function versionWords(min: string | null | undefined, max: string | null | undefined): string {
  if (min && max) return min === max ? `version ${min}` : `versions ${min} to ${max}`;
  if (min) return `version ${min} and later`;
  if (max) return `up to version ${max}`;
  return '';
}

/** Who an override is for, in words: "Low-end devices · Android · US, GB". */
export function targetingWords(targeting: Targeting, audienceName?: string | null): string {
  const parts = [
    targeting.audience_id ? audienceName || 'a removed audience' : '',
    targeting.platforms.map(platformWord).join(' and '),
    countryWords(targeting.countries),
    versionWords(targeting.min_version, targeting.max_version),
  ].filter(Boolean);
  return parts.length ? parts.join(' · ') : 'Everyone';
}

/* ─── audience rules ─── */
const rangeWords = (range: NumberRange | null | undefined, unit: string, prefix = ''): string => {
  if (!range) return '';
  const { min, max } = range;
  if (min != null && max != null) return `${prefix}${min}–${max} ${unit}`;
  if (min != null) return `${prefix}${min}+ ${unit}`;
  if (max != null) return `${prefix}up to ${max} ${unit}`;
  return '';
};

/** An audience's rules in a short line, device rules first. */
export function rulesSummary(rules: AudienceRules): string {
  const events = (rules.events ?? []).map((item) => `${item.missing ? 'never sent' : 'sent'} ${item.event}${item.param ? ` with ${item.param} = ${(item.values ?? []).join(' or ')}` : ''}`);
  const parts = [
    (rules.platforms ?? []).map(platformWord).join(' and '),
    countryWords(rules.countries ?? []),
    versionWords(rules.min_version, rules.max_version),
    (rules.device_tiers ?? []).length ? `${(rules.device_tiers ?? []).join('/')} devices` : '',
    rangeWords(rules.ram_mb, 'MB RAM'),
    rangeWords(rules.days_since_install, 'days since install'),
    rules.random_percent ? `a random ${rules.random_percent}% of players` : '',
    rules.payer === true ? 'has paid' : rules.payer === false ? 'never paid' : '',
    rangeWords(rules.lifetime_revenue, 'USD earned'),
    rangeWords(rules.level_completed, '', 'level ').trim(),
    rangeWords(rules.active_days, 'active days'),
    rangeWords(rules.days_since_seen, 'days since seen'),
    rules.organic === true ? 'organic installs' : rules.organic === false ? 'paid installs' : '',
    (rules.media_sources ?? []).length ? `from ${(rules.media_sources ?? []).join(', ')}` : '',
    (rules.campaigns ?? []).length ? `campaign ${(rules.campaigns ?? []).join(', ')}` : '',
    ...events,
  ].filter(Boolean);
  return parts.length ? parts.join(' · ') : 'Every player';
}

export type AudienceEventRule = EventRule & { does: 'did' | 'didnt'; min_count: number; days: number };

/** The shared event-rule rows as an audience's event conditions. */
export function toEventConditions(rules: AudienceEventRule[]): { conditions: EventCondition[]; error: string } {
  const conditions: EventCondition[] = [];
  for (const rule of rules) {
    if (!rule.event) return { conditions: [], error: 'Pick an event for each event rule, or remove the rule.' };
    if (!Number.isInteger(rule.min_count) || rule.min_count < 1 || rule.min_count > 1_000_000) return { conditions: [], error: 'Event count must be from 1 to 1,000,000.' };
    if (!Number.isInteger(rule.days) || rule.days < 1 || rule.days > 30) return { conditions: [], error: 'Event look-back must be from 1 to 30 days.' };
    const op = rule.op || 'eq';
    const condition: EventCondition = { event: rule.event, missing: rule.does === 'didnt', min_count: rule.min_count, days: rule.days };
    if (rule.param) {
      condition.param = rule.param;
      if (op === 'eq' || op === 'ne') {
        const values = rule.value.split(',').map((item) => item.trim()).filter(Boolean);
        if (!values.length) return { conditions: [], error: `Give a value for ${rule.param}.` };
        condition.op = op === 'ne' ? 'neq' : 'eq';
        condition.values = values;
      } else {
        if (!rule.value.trim()) return { conditions: [], error: `Give a value for ${rule.param}.` };
        if (['gt', 'gte', 'lt', 'lte'].includes(op) && !Number.isFinite(Number(rule.value))) return { conditions: [], error: `Give a number for ${rule.param}.` };
        condition.op = op as EventCondition['op'];
        condition.value = rule.value.trim();
      }
    }
    conditions.push(condition);
  }
  return { conditions, error: '' };
}

export const fromEventConditions = (conditions: EventCondition[] = []): AudienceEventRule[] => conditions.map((item) => ({
  event: item.event, param: item.param ?? '', op: item.op === 'neq' ? 'ne' : item.op ?? 'eq',
  value: item.values?.join(', ') ?? item.value ?? '', does: item.missing ? 'didnt' : 'did',
  min_count: item.min_count ?? 1, days: item.days ?? 30,
}));

/* ─── tests ─── */
export const STATUS_WORDS: Record<TestStatus, string> = { draft: 'Draft', running: 'Running', finishing: 'Finishing', paused: 'Paused', ended: 'To decide', decided: 'Decided' };
export const STATE_TAGS: Record<ResultState, { label: string; kind: 'ok' | 'info' | 'warn' | 'bad' | 'plain' }> = {
  waiting: { label: 'Waiting for players', kind: 'plain' },
  collecting: { label: 'Collecting', kind: 'info' },
  winner: { label: 'Has a winner', kind: 'ok' },
  control_wins: { label: 'Current values win', kind: 'ok' },
  inconclusive: { label: 'No clear winner', kind: 'warn' },
  finishing: { label: 'Finishing', kind: 'info' },
  broken: { label: 'Split broken', kind: 'bad' },
};

/** Tests by what they need next: running (with finishing and paused), to decide, drafts, past. */
export function groupTests(tests: Experiment[]): Record<'running' | 'decide' | 'drafts' | 'past', Experiment[]> {
  const groups = { running: [] as Experiment[], decide: [] as Experiment[], drafts: [] as Experiment[], past: [] as Experiment[] };
  for (const test of tests) {
    if (test.status === 'ended') groups.decide.push(test);
    else if (test.status === 'running' || test.status === 'finishing' || test.status === 'paused') groups.running.push(test);
    else if (test.status === 'draft') groups.drafts.push(test);
    else groups.past.push(test);
  }
  return groups;
}

export const testKeys = (test: Pick<ExperimentDefinition, 'variants'>): string[] => [...new Set(test.variants.flatMap((variant) => Object.keys(variant.values)))].sort();

/** Who a test reaches, in words: "50% of players", "10% of new players in Low-end". */
export const whoWords = (percent: number, audienceName: string | null | undefined, enrol: 'new' | 'all'): string => {
  const players = enrol === 'new' ? 'new players' : 'players';
  return `${percent}% of ${audienceName ? `${enrol === 'new' ? 'new players in ' : ''}${audienceName}` : players}`;
};

/** An audience of buyers only: a test aimed at it lets them in by itself. */
export const onlyBuyers = (audience: { rules: AudienceRules } | undefined): boolean => audience?.rules.payer === true;

/** Whether players who buy can be in a test: the game lets them, the test adds them, or it is aimed at them. */
export function buyersWords(test: { include_buyers?: boolean }, audience: { rules: AudienceRules } | undefined, keptOut: boolean): string {
  if (onlyBuyers(audience)) return 'Only them';
  if (audience?.rules.payer === false) return 'Not in this audience';
  return !keptOut || test.include_buyers ? 'Included' : 'Kept out';
}

/** The short visible summary of a test's choices. */
export function testSummary(test: Pick<ExperimentDefinition, 'variants' | 'share_percent' | 'enrol' | 'goal' | 'guardrails' | 'include_buyers'>, audienceName?: string | null): string {
  const keys = testKeys(test);
  const checks = test.guardrails.length;
  return [
    keys.length ? keys.join(', ') : 'no variables yet',
    `${test.variants.length} variants`,
    whoWords(test.share_percent, audienceName, test.enrol),
    test.include_buyers ? 'buyers included' : '',
    `goal: ${metricLabel(test.goal)}`,
    checks ? `${checks} safety check${checks === 1 ? '' : 's'}` : 'no safety checks',
  ].filter(Boolean).join(' · ');
}

export function daysRunning(startedAt: string | null, endedAt: string | null, now = Date.now()): number {
  if (!startedAt) return 0;
  const end = endedAt ? Date.parse(endedAt) : now;
  return Math.max(0, Math.floor((end - Date.parse(startedAt)) / 86_400_000));
}

export function decisionWords(decision: Decision, names: Record<string, string>, audienceName?: string | null): string {
  const name = names[decision.variant] ?? decision.variant;
  if (decision.outcome === 'kept_control') return `Kept the current values (${name}).`;
  if (decision.outcome === 'shipped_to_audience') return `Shipped ${name} to ${audienceName || 'one audience'}.`;
  return `Shipped ${name} to everyone.`;
}

/* ─── change log ─── */
const ACTIONS: Record<string, string> = {
  publish: 'Published', rollback: 'Restored', settings: 'Changed settings', 'variable.save': 'Saved variable', 'variable.archive': 'Archived variable',
  'override.save': 'Saved override', 'override.delete': 'Deleted override', 'override.order': 'Reordered overrides',
  'request.create': 'Requested variable', 'request.accepted': 'Accepted request', 'request.declined': 'Declined request',
  'audience.save': 'Saved audience', 'audience.delete': 'Deleted audience', 'experiment.save': 'Saved test', 'experiment.delete': 'Deleted draft test',
  'experiment.start': 'Started test', 'experiment.share': 'Changed test’s share', 'experiment.queue': 'Queued test', 'experiment.unqueue': 'Took test out of the queue', 'experiment.order': 'Reordered the test queue', 'experiment.pause': 'Paused test', 'experiment.resume': 'Resumed test', 'experiment.extend': 'Extended test', 'experiment.finishing': 'Test stopped taking new players', 'experiment.end': 'Ended test',
  'experiment.decide': 'Decided test', 'goal.save': 'Saved goal', 'goal.delete': 'Deleted goal', 'proposal.create': 'Proposed',
  'feature.on': 'Remote Config turned on', 'feature.off': 'Remote Config turned off',
  'proposal.approved': 'Approved proposal', 'proposal.rejected': 'Rejected proposal', 'proposal.failed': 'Approved, but it failed',
};
export const actionWords = (action: string): string => ACTIONS[action] ?? action.replace(/[._]/g, ' ');

/** What a change-log row changed, briefly: settings and publishes list their changes. */
export function auditDetail(row: Pick<AuditRow, 'action' | 'after'>): string {
  const after = row.after;
  if (row.action === 'settings' && after && typeof after === 'object' && !Array.isArray(after)) return Object.entries(after).map(([key, value]) => `${key.replace(/_/g, ' ')} ${valueText(value)}`).join(', ');
  if ((row.action === 'publish' || row.action === 'rollback') && Array.isArray(after)) return after.map((item) => changeWords(item as ConfigChange)).join('; ');
  return '';
}

/** What a change-log row is about, by name: the saved item's name, a test's name, else the target unless it is an ID. */
export function auditTarget(row: Pick<AuditRow, 'target' | 'after'> & { action?: string }, names: Record<string, string> = {}): string {
  if (row.action?.startsWith('feature.')) return ''; // the action already says which feature
  const after = row.after && typeof row.after === 'object' && !Array.isArray(row.after) ? (row.after as Record<string, unknown>) : {};
  const named = typeof after.name === 'string' ? after.name : typeof after.title === 'string' ? after.title : null;
  if (named) return named;
  if (row.target && names[row.target]) return names[row.target]!;
  return row.target && !/^[0-9a-f-]{10,}$/.test(row.target) && row.target !== 'settings' ? row.target : '';
}

/* ─── learnings ─── */
export const effectsText = (effects: Record<string, number>): string => Object.entries(effects).map(([metric, value]) => `${metricLabel(metric)} ${relativeText(value)}`).join(', ') || '—';
