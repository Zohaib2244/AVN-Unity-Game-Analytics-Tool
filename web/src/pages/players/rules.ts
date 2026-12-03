// The pure parts of the Players page: what a rule says, what a metric column is called and shows, which
// rules are complete enough to send, and the order the server returns players in (mirrored here so the
// list on screen always agrees with its sort header, even while a newer answer is loading).
import { OP_WORDS, valuelessOp } from '@/lib/conditions';
import { operatorLabel } from '@/lib/filters';
import { analysisDate, number, type Timezone } from '@/lib/format';
import type { EventRule, MetricAgg, PlayerMetric, PlayerRow, PlayerRulesBody, RuleTest } from '@/lib/types';

/** What an added column can show, in the order the column editor offers it; "Its value" covers the three value_* kinds. */
export const SHOW_CHOICES: Array<[MetricAgg, string]> = [['count', 'How many times'], ['max', 'Highest'], ['min', 'Lowest'], ['sum', 'Total'], ['first', 'First time'], ['last', 'Last time'], ['value_last', 'Its value']];
/** Which of a parameter's values a value column shows. */
export const VALUE_CHOICES: Array<[MetricAgg, string]> = [['value_last', 'Latest'], ['value_first', 'First'], ['value_common', 'Most common']];
export const isValueAgg = (agg: string | undefined): boolean => agg === 'value_last' || agg === 'value_first' || agg === 'value_common';
/** Kinds that need the parameter they compare, total or show (`of`). */
export const needsOf = (agg: string | undefined): boolean => agg === 'max' || agg === 'min' || agg === 'sum' || isValueAgg(agg);
/** The most a Players view adds (PlayerRules.metrics in models.py). */
export const MAX_METRICS = 3;
export const BASE_SORTS: Array<[string, string]> = [['last_seen', 'Last active'], ['first_seen', 'First seen'], ['events', 'Events'], ['sessions', 'Sessions'], ['playtime', 'Total playtime'], ['version', 'App version'], ['session_length', 'Average session'], ['level', 'Level'], ['country', 'Country'], ['player', 'Player'], ['campaign', 'Campaign'], ['earned', 'Earned'], ['paid_back', 'Paid back']];

/** The columns the table can show: which ones are on until the person changes it. Campaign, Earned and Paid back appear only when the game has such values. */
export const COLUMN_CHOICES: Array<{ key: string; label: string; on: boolean; note?: string }> = [
  { key: 'campaign', label: 'Campaign', on: true }, { key: 'level', label: 'Level', on: true, note: 'highest reached' }, { key: 'earned', label: 'Earned', on: true, note: 'ad revenue' },
  { key: 'paid_back', label: 'Paid back', on: true }, { key: 'playtime', label: 'Playtime', on: true }, { key: 'sessions', label: 'Sessions', on: true }, { key: 'events', label: 'Events', on: true },
  { key: 'last_seen', label: 'Last active', on: true }, { key: 'first_seen', label: 'First seen', on: false }, { key: 'version', label: 'App version', on: false }, { key: 'session_length', label: 'Avg session', on: false },
  { key: 'country', label: 'Country', on: true },
];
export const PAGE_SIZE = 50;

/** "level_start · level ≥ 12" or just the event. */
export const ruleSubject = (rule: EventRule): string => `${rule.event}${rule.param ? ` · ${rule.param}${rule.op === 'exists' ? '' : ` ${operatorLabel(rule.op)} ${rule.value}`}` : ''}`;

/** Every parameter test of a rule: its own (param, op, value), then its further `tests`. */
export const ruleTests = (rule: EventRule): RuleTest[] => [...(rule.param ? [{ param: rule.param, op: rule.op || 'eq', value: rule.value }] : []), ...(rule.tests || []).filter((test) => test.param)];

/** What a column is about, in a word: the value its event is narrowed to ("rate_us"), else the event. */
const columnSubject = (rule: EventRule): string => (rule.param && (rule.op || 'eq') === 'eq' && rule.value ? rule.value : rule.event);

/** The column's heading: short, so it fits above its cells; the whole meaning is metricSentence (the heading's tooltip). */
export function metricLabel(metric: EventRule): string {
  if (metric.label) return metric.label;
  const agg = metric.agg || 'count';
  const of = metric.of || metric.param || '?';
  if (agg === 'max' || agg === 'min' || agg === 'sum') return `${{ max: 'Highest', min: 'Lowest', sum: 'Total' }[agg]} ${of} · ${metric.event}`;
  if (isValueAgg(agg)) return `${{ value_last: '', value_first: 'First ', value_common: 'Most common ' }[agg as 'value_last']}${of} · ${columnSubject(metric)}`;
  return `${{ count: 'Times', first: 'First time', last: 'Last time' }[agg as 'count']} · ${columnSubject(metric)}`;
}

/** The column in plain words: "ITEM from SCREEN_ANALYSIS where SCREEN equals rate_us (latest)". */
export function metricSentence(metric: EventRule): string {
  const tests = ruleTests(metric).map((test) => `${test.param} ${OP_WORDS[test.op] ?? test.op}${valuelessOp(test.op) ? '' : ` ${test.value}`}`);
  const event = `${metric.event || '…'}${tests.length ? ` where ${tests.join(' and ')}` : ''}`;
  const of = metric.of || metric.param || '…';
  switch (metric.agg || 'count') {
    case 'value_last': return `${of} from ${event} (latest)`;
    case 'value_first': return `${of} from ${event} (first)`;
    case 'value_common': return `${of} from ${event} (most common)`;
    case 'max': return `Highest ${of} on ${event}`;
    case 'min': return `Lowest ${of} on ${event}`;
    case 'sum': return `Total ${of} on ${event}`;
    case 'first': return `When they first did ${event}`;
    case 'last': return `When they last did ${event}`;
    default: return `How many times they did ${event}`;
  }
}

/** A value column holds what the game sent: numbers as numbers, anything else as the text it is. */
export const metricValue = (metric: EventRule, value: number | string | null | undefined, timezone: Timezone = 'local'): string =>
  value == null || value === '' ? '—' : metric.agg === 'first' || metric.agg === 'last' ? analysisDate(String(value), timezone) : isValueAgg(metric.agg) && typeof value === 'string' ? value : number(Number(value));

/** The rules with an event, normalised (no parameter → no test; "any value" → no value; further tests only with
 * a parameter, and only after a first test), private `_` keys dropped. */
export function usableRules<T extends EventRule>(list: T[]): T[] {
  return list.filter((rule) => rule.event).map(({ event, param, op, value, tests, ...rest }) => {
    const more = param ? (tests || []).filter((test) => test.param).map((test) => ({ param: test.param, op: test.op || 'eq', value: valuelessOp(test.op || 'eq') ? '' : test.value || '' })) : [];
    return {
      event, param: param || '', op: param ? op || 'eq' : 'eq', value: param && op !== 'exists' ? value || '' : '',
      ...(more.length ? { tests: more } : {}),
      ...Object.fromEntries(Object.entries(rest).filter(([key]) => !key.startsWith('_'))),
    } as T;
  });
}

/** What the server is asked: every usable condition and metric with their defaults filled in. */
export const rulesBody = (view: { conditions: EventRule[]; metrics: EventRule[] }): PlayerRulesBody => ({
  conditions: usableRules(view.conditions).map((rule) => ({ ...rule, does: rule.does || 'did', min_times: rule.min_times || 1 })),
  metrics: usableRules(view.metrics).map((rule) => ({ ...rule, agg: rule.agg || 'count' })),
});

export const sortOptions = (metrics: PlayerMetric[]): Array<[string, string]> => [...BASE_SORTS, ...metrics.map((metric, position): [string, string] => [`metric${position}`, metricLabel(metric)])];

/** The sort the server knows; anything else (a column that was removed) falls back to last active. */
export const validSort = (sort: string, metrics: PlayerMetric[]): string => (sortOptions(metrics).some(([key]) => key === sort) ? sort : 'last_seen');

/** A column removed from `metrics` at `removed`: the sort follows the columns after it, and a sort on it goes back to last active. */
export function sortAfterRemoval(sort: string, removed: number): string {
  const match = /^metric(\d+)$/.exec(sort);
  if (!match) return sort;
  const position = Number(match[1]);
  return position === removed ? 'last_seen' : position > removed ? `metric${position - 1}` : sort;
}

const metricIndex = (sort: string): number => Number(sort.replace('metric', ''));
export const isTimeSort = (sort: string, metrics: PlayerMetric[]): boolean => ['last_seen', 'first_seen', 'version'].includes(sort) || ['first', 'last'].includes(metrics[metricIndex(sort)]?.agg || '');

export function orderLabel(sort: string, order: 'asc' | 'desc', metrics: PlayerMetric[]): string {
  if (sort === 'session_length' || sort === 'playtime') return order === 'desc' ? 'Longest first' : 'Shortest first';
  const time = isTimeSort(sort, metrics);
  return order === 'desc' ? (time ? 'Newest first' : 'Highest first') : time ? 'Oldest first' : 'Lowest first';
}

/** A version as numbers so 1.10 sorts after 1.9 (the server's version_key). */
export const versionKey = (version: string | null | undefined): number[] => (version || '').split(/[.\-+ ]/).map((part) => Number.parseInt(part, 10)).map((part) => (Number.isFinite(part) ? part : 0));

const sortValue = (row: PlayerRow, sort: string): number | string | null => {
  switch (sort) {
    case 'last_seen': return row.last_seen;
    case 'first_seen': return row.first_seen;
    case 'events': return row.events;
    case 'sessions': return row.sessions;
    case 'session_length': return row.avg_session_seconds;
    case 'playtime': return row.total_play_seconds;
    case 'version': return row.app_version;
    case 'level': return row.highest_level ?? null;
    case 'country': return row.country;
    case 'player': return row.player;
    case 'campaign': return row.value?.campaign ?? null;
    case 'earned': return row.value ? row.value.earned : null;
    case 'paid_back': return row.value?.paid_back ?? null;
    default: return sort.startsWith('metric') ? row.metrics?.[metricIndex(sort)] ?? null : row.last_seen;
  }
};
const compareValues = (a: number | string, b: number | string, sort: string): number => {
  if (sort === 'version') { const [x, y] = [versionKey(String(a)), versionKey(String(b))]; for (let i = 0; i < Math.max(x.length, y.length); i++) { const d = (x[i] || 0) - (y[i] || 0); if (d) return d; } return 0; }
  if (typeof a === 'number' && typeof b === 'number') return a - b;
  return String(a) < String(b) ? -1 : String(a) > String(b) ? 1 : 0;
};

/** The server's order: empty values last, then the key, then last active (newest first), then the ID. */
export function playerComparator(sort: string, order: 'asc' | 'desc'): (a: PlayerRow, b: PlayerRow) => number {
  const direction = order === 'asc' ? 1 : -1;
  return (a, b) => {
    const [x, y] = [sortValue(a, sort), sortValue(b, sort)];
    if (x == null || y == null) return x == null && y == null ? tieBreak(a, b) : x == null ? 1 : -1;
    return compareValues(x, y, sort) * direction || tieBreak(a, b);
  };
}
const tieBreak = (a: PlayerRow, b: PlayerRow): number => (a.last_seen < b.last_seen ? 1 : a.last_seen > b.last_seen ? -1 : a.player < b.player ? -1 : a.player > b.player ? 1 : 0);
