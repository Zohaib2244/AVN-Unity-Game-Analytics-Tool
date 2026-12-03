import { describe, expect, it } from 'vitest';
import type { PlayerRow } from '@/lib/types';
import { metricLabel, metricSentence, metricValue, orderLabel, playerComparator, ruleSubject, rulesBody, sortAfterRemoval, usableRules, validSort, versionKey } from './rules';

describe('ruleSubject', () => {
  it('names the event, the parameter test when there is one', () => {
    expect(ruleSubject({ event: 'level_start', param: '', op: 'eq', value: '' })).toBe('level_start');
    expect(ruleSubject({ event: 'level_start', param: 'level', op: 'gte', value: '12' })).toBe('level_start · level ≥ 12');
    expect(ruleSubject({ event: 'purchase', param: 'sku', op: 'exists', value: 'x' })).toBe('purchase · sku');
  });
});

describe('metricLabel', () => {
  it('keeps a given label', () => expect(metricLabel({ event: 'a', param: '', op: 'eq', value: '', agg: 'sum', label: 'Spend' })).toBe('Spend'));
  it('says Highest / Lowest / Total of the parameter', () => {
    expect(metricLabel({ event: 'purchase', param: '', op: 'eq', value: '', agg: 'sum', of: 'price' })).toBe('Total price · purchase');
    expect(metricLabel({ event: 'level_end', param: 'score', op: 'exists', value: '', agg: 'max' })).toBe('Highest score · level_end');
    expect(metricLabel({ event: 'level_end', param: '', op: 'eq', value: '', agg: 'min' })).toBe('Lowest ? · level_end');
  });
  it('counts and first/last times name what they count: the narrowed value, else the event', () => {
    expect(metricLabel({ event: 'ad_shown', param: '', op: 'eq', value: '' })).toBe('Times · ad_shown');
    expect(metricLabel({ event: 'ad_shown', param: 'format', op: 'eq', value: 'rewarded', agg: 'first' })).toBe('First time · rewarded');
    expect(metricLabel({ event: 'ad_shown', param: 'format', op: 'ne', value: 'banner', agg: 'last' })).toBe('Last time · ad_shown');
  });
  it('value columns are short: the parameter, then what it is about', () => {
    const rating = { event: 'SCREEN_ANALYSIS', param: 'SCREEN', op: 'eq', value: 'rate_us', of: 'ITEM' };
    expect(metricLabel({ ...rating, agg: 'value_last' })).toBe('ITEM · rate_us');
    expect(metricLabel({ ...rating, agg: 'value_first' })).toBe('First ITEM · rate_us');
    expect(metricLabel({ ...rating, agg: 'value_common' })).toBe('Most common ITEM · rate_us');
    expect(metricLabel({ ...rating, agg: 'value_last', label: 'Rating' })).toBe('Rating');
  });
});

describe('metricSentence', () => {
  const rating = { event: 'SCREEN_ANALYSIS', param: 'SCREEN', op: 'eq', value: 'rate_us', of: 'ITEM' };
  it('says a value column in plain words', () => {
    expect(metricSentence({ ...rating, agg: 'value_last' })).toBe('ITEM from SCREEN_ANALYSIS where SCREEN equals rate_us (latest)');
    expect(metricSentence({ ...rating, agg: 'value_common', tests: [{ param: 'SOURCE', op: 'exists', value: '' }] })).toBe('ITEM from SCREEN_ANALYSIS where SCREEN equals rate_us and SOURCE exists (most common)');
  });
  it('says the other kinds too', () => {
    expect(metricSentence({ event: 'ad_shown', param: '', op: 'eq', value: '' })).toBe('How many times they did ad_shown');
    expect(metricSentence({ event: 'purchase', param: '', op: 'eq', value: '', agg: 'sum', of: 'price' })).toBe('Total price on purchase');
    expect(metricSentence({ event: 'level_end', param: 'level', op: 'gte', value: '3', agg: 'first' })).toBe('When they first did level_end where level ≥ 3');
  });
});

describe('metricValue', () => {
  const count = { event: 'a', param: '', op: 'eq', value: '', agg: 'count' as const };
  const last = { ...count, agg: 'last' as const };
  it('shows a dash for nothing', () => { expect(metricValue(count, null)).toBe('—'); expect(metricValue(last, undefined)).toBe('—'); });
  it('formats numbers', () => expect(metricValue(count, 12345)).toBe(new Intl.NumberFormat().format(12345)));
  it('formats first / last as a date', () => expect(metricValue(last, '2024-05-01T10:00:00Z', 'utc')).toMatch(/2024/));
  it('shows a value column as sent: numbers formatted, text as it is, nothing as a dash', () => {
    const value = { ...count, agg: 'value_last' as const, of: 'ITEM' };
    expect(metricValue(value, 4)).toBe('4');
    expect(metricValue(value, 2.5)).toBe(new Intl.NumberFormat().format(2.5));
    expect(metricValue(value, 'rate_us')).toBe('rate_us');
    expect(metricValue(value, '2026-01-01')).toBe('2026-01-01');
    expect(metricValue(value, null)).toBe('—');
  });
});

describe('usableRules', () => {
  it('drops rules without an event and private keys, normalises the test', () => {
    expect(usableRules([
      { event: '', param: 'x', op: 'eq', value: '1' },
      { event: 'a', param: '', op: 'gt', value: '3', does: 'did', _draft: true } as never,
      { event: 'b', param: 'p', op: '', value: '2' },
      { event: 'c', param: 'p', op: 'exists', value: 'ignored', min_times: 3 },
    ])).toEqual([
      { event: 'a', param: '', op: 'eq', value: '', does: 'did' },
      { event: 'b', param: 'p', op: 'eq', value: '2' },
      { event: 'c', param: 'p', op: 'exists', value: '', min_times: 3 },
    ]);
  });
  it('keeps further tests only with a parameter and after a first test', () => {
    expect(usableRules([
      { event: 'a', param: 'p', op: 'eq', value: '1', tests: [{ param: '', op: 'eq', value: 'x' }, { param: 'q', op: 'exists', value: 'gone' }, { param: 'r', op: '', value: '2' }] },
      { event: 'b', param: '', op: 'eq', value: '', tests: [{ param: 'q', op: 'eq', value: '1' }] },
    ])).toEqual([
      { event: 'a', param: 'p', op: 'eq', value: '1', tests: [{ param: 'q', op: 'exists', value: '' }, { param: 'r', op: 'eq', value: '2' }] },
      { event: 'b', param: '', op: 'eq', value: '' },
    ]);
  });
  it('rulesBody fills the defaults the server expects', () => {
    expect(rulesBody({ conditions: [{ event: 'a', param: '', op: 'eq', value: '' }], metrics: [{ event: 'b', param: '', op: 'eq', value: '' }] }))
      .toEqual({ conditions: [{ event: 'a', param: '', op: 'eq', value: '', does: 'did', min_times: 1 }], metrics: [{ event: 'b', param: '', op: 'eq', value: '', agg: 'count' }] });
  });
});

describe('sort options', () => {
  const metrics = rulesBody({ conditions: [], metrics: [{ event: 'a', param: '', op: 'eq', value: '', agg: 'first' }] }).metrics;
  it('falls back to last active when the column is gone', () => { expect(validSort('metric0', metrics)).toBe('metric0'); expect(validSort('metric1', metrics)).toBe('last_seen'); });
  it('words the order by what is sorted', () => {
    expect(orderLabel('last_seen', 'desc', [])).toBe('Newest first');
    expect(orderLabel('events', 'asc', [])).toBe('Lowest first');
    expect(orderLabel('playtime', 'desc', [])).toBe('Longest first');
    expect(orderLabel('metric0', 'asc', metrics)).toBe('Oldest first');
    expect(orderLabel('metric0', 'asc', [{ ...metrics[0]!, agg: 'value_first', of: 'ITEM' }])).toBe('Lowest first');
  });
  it('follows the columns when one is removed', () => {
    expect(sortAfterRemoval('metric1', 1)).toBe('last_seen');
    expect(sortAfterRemoval('metric2', 0)).toBe('metric1');
    expect(sortAfterRemoval('metric0', 1)).toBe('metric0');
    expect(sortAfterRemoval('events', 0)).toBe('events');
  });
});

describe('playerComparator', () => {
  const row = (player: string, patch: Partial<PlayerRow>): PlayerRow => ({ player, events: 1, sessions: 1, avg_session_seconds: 10, total_play_seconds: 10, first_seen: '2024-01-01T00:00:00Z', last_seen: '2024-01-02T00:00:00Z', platform: null, app_version: null, country: null, environment: null, has_user_id: 0, metrics: [], ...patch });
  it('sorts by the key, empty values last, then last active newest first, then the ID', () => {
    const rows = [row('b', { events: 2 }), row('a', { events: 2 }), row('c', { events: 5 }), row('d', { avg_session_seconds: null, events: 9, last_seen: '2024-03-01T00:00:00Z' }), row('e', { events: 2, last_seen: '2024-02-01T00:00:00Z' })];
    expect([...rows].sort(playerComparator('events', 'desc')).map((r) => r.player)).toEqual(['d', 'c', 'e', 'a', 'b']);
    expect([...rows].sort(playerComparator('events', 'asc')).map((r) => r.player)).toEqual(['e', 'a', 'b', 'c', 'd']);
    expect([...rows].sort(playerComparator('session_length', 'asc')).map((r) => r.player)).toEqual(['e', 'a', 'b', 'c', 'd']);
  });
  it('orders versions by their numbers and metric columns by position', () => {
    expect(versionKey('1.10.2')).toEqual([1, 10, 2]);
    const rows = [row('a', { app_version: '1.9', metrics: [3] }), row('b', { app_version: '1.10', metrics: [null] }), row('c', { app_version: null, metrics: [7] })];
    expect([...rows].sort(playerComparator('version', 'desc')).map((r) => r.player)).toEqual(['b', 'a', 'c']);
    expect([...rows].sort(playerComparator('metric0', 'desc')).map((r) => r.player)).toEqual(['c', 'a', 'b']);
  });
  it('orders a text value column as the server does: as text, empty values last', () => {
    const rows = [row('a', { metrics: ['9'] }), row('b', { metrics: [null] }), row('c', { metrics: ['10'] }), row('d', { metrics: ['later'] })];
    expect([...rows].sort(playerComparator('metric0', 'asc')).map((r) => r.player)).toEqual(['c', 'a', 'd', 'b']);
    expect([...rows].sort(playerComparator('metric0', 'desc')).map((r) => r.player)).toEqual(['d', 'a', 'c', 'b']);
  });
});
