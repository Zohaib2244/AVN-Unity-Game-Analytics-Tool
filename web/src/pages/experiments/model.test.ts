import { describe, expect, it } from 'vitest';
import {
  METRIC_NAMES, actionWords, auditDetail, auditTarget, boundsError, boundsText, changeWords, daysRunning, decisionWords, differenceText, effectsText,
  formatMetric, fromEventConditions, groupTests, metricGroup, parseValue, rangeFrom, rangeText, rulesSummary, serverMessage, targetingWords,
  buyersWords, testSummary, toEventConditions, valueText, whoWords, figureText,
} from './model';
import type { Experiment } from './types';

describe('metric figures', () => {
  it('shows rates as percentages, money in dollars and counts with one decimal', () => {
    expect(formatMetric('retention_d1', 0.3524)).toBe('35.2%');
    expect(formatMetric('revenue_d7', 0.0213)).toBe('$0.021');
    expect(formatMetric('ads_per_day', 3.456)).toBe('3.5');
    expect(formatMetric('retention_d1', null)).toBe('—');
  });
  it('signs differences in their unit with a real minus', () => {
    expect(differenceText('retention_d1', 0.012)).toBe('+1.2 pts');
    expect(differenceText('retention_d1', -0.003)).toBe('−0.3 pts');
    expect(differenceText('revenue_d1', -0.004)).toBe('−$0.004');
    expect(differenceText('sessions_per_day', 0.25)).toBe('+0.3');
    expect(rangeText('retention_d1', -0.003, 0.027)).toBe('−0.3 to +2.7 pts');
    expect(rangeText('revenue_d1', 0.001, 0.02)).toBe('+$0.001 to +$0.020');
  });
});

describe('variable values', () => {
  it('parses what was typed for each type', () => {
    expect(parseValue('int', '90')).toEqual({ ok: true, value: 90 });
    expect(parseValue('int', '9.5')).toEqual({ ok: false, error: 'Use a whole number.' });
    expect(parseValue('float', '0.25')).toEqual({ ok: true, value: 0.25 });
    expect(parseValue('float', 'abc').ok).toBe(false);
    expect(parseValue('bool', 'Yes')).toEqual({ ok: true, value: true });
    expect(parseValue('bool', 'maybe').ok).toBe(false);
    expect(parseValue('json', '{"a": 1}')).toEqual({ ok: true, value: { a: 1 } });
    expect(parseValue('json', '3').ok).toBe(false);
    expect(parseValue('string', ' x ')).toEqual({ ok: true, value: ' x ' });
  });
  it('checks bounds and describes them', () => {
    const spec = { type: 'int' as const, min: 30, max: 180, allowed: null };
    expect(boundsError(spec, 20)).toBe('Below the minimum 30.');
    expect(boundsError(spec, 60)).toBe('');
    expect(boundsError({ type: 'string', min: null, max: null, allowed: ['a', 'b'] }, 'c')).toBe('Use one of: a, b.');
    expect(boundsText(spec)).toBe('30 to 180');
    expect(boundsText({ min: null, max: null, allowed: null })).toBe('—');
    expect(valueText({ a: 1 })).toBe('{"a":1}');
    expect(valueText(false)).toBe('false');
  });
  it('reads ranges', () => {
    expect(rangeFrom('', '')).toEqual({ range: null, error: '' });
    expect(rangeFrom('5', '')).toEqual({ range: { min: 5 }, error: '' });
    expect(rangeFrom('9', '2').error).toMatch(/above/);
  });
  it('strips validation prefixes from server messages', () => {
    expect(serverMessage(': Value error, The default must be a whole number')).toBe('The default must be a whole number');
    expect(serverMessage('rules · ram_mb: Value error, Give a minimum, a maximum or both')).toBe('Give a minimum, a maximum or both');
    expect(serverMessage('Someone published in the meantime.')).toBe('Someone published in the meantime.');
  });
});

describe('config wording', () => {
  it('says what a publish changes', () => {
    expect(changeWords({ what: 'variable changed', key: 'ad_interval', before: 90, after: 60, details: ['default'] })).toBe('ad_interval: 90 → 60');
    expect(changeWords({ what: 'variable changed', key: 'ad_interval', before: 90, after: 90, details: ['max'] })).toBe('ad_interval: max changed');
    expect(changeWords({ what: 'variable added', key: 'coins', after: 5 })).toBe('New variable coins = 5');
    expect(changeWords({ what: 'override order changed' })).toBe('Overrides reordered');
  });
  it('says who an override is for', () => {
    const none = { audience_id: null, platforms: [], countries: [], min_version: null, max_version: null };
    expect(targetingWords(none)).toBe('Everyone');
    expect(targetingWords({ ...none, audience_id: 'a1', platforms: ['android'], countries: ['US', 'GB'], min_version: '1.2' }, 'Low-end')).toBe('Low-end · Android · United States, United Kingdom · version 1.2 and later');
    expect(targetingWords({ ...none, countries: ['IN', 'BR', 'ID', 'PH', 'VN'] })).toBe('India, Brazil, Indonesia +2');
  });
  it('lists the changes of a publish in the change log', () => {
    expect(auditDetail({ action: 'publish', after: [{ what: 'variable removed', key: 'x' }] })).toBe('x removed');
    expect(auditDetail({ action: 'settings', after: { kill: true } })).toBe('kill true');
    expect(auditTarget({ target: 'ef1cdac207', after: null }, { ef1cdac207: 'Bigger coins' })).toBe('Bigger coins');
    expect(auditTarget({ target: '03a1108d-308b-4c', after: { name: 'Payers' } })).toBe('Payers');
    expect(auditTarget({ target: 'ef1cdac207', after: null })).toBe('');
    expect(auditTarget({ target: 'ad_interval', after: { key: 'ad_interval' } })).toBe('ad_interval');
  });
  it('words the feature switch in plain words and leaves its id out', () => {
    expect(actionWords('feature.on')).toBe('Remote Config turned on');
    expect(actionWords('feature.off')).toBe('Remote Config turned off');
    expect(auditTarget({ action: 'feature.on', target: 'remote_config', after: { enabled: true } })).toBe('');
    expect(auditTarget({ action: 'variable.save', target: 'ad_interval', after: null })).toBe('ad_interval');
  });
  it('groups the measures by what they measure, not by first letter', () => {
    expect([...new Set(METRIC_NAMES.map((name) => metricGroup({ value: name })))]).toEqual(['Retention', 'Revenue', 'Engagement', 'Quality']);
    expect(metricGroup({ value: 'payer_d7' })).toBe('Revenue');
    expect(metricGroup({ value: '' })).toBe('No measure');
  });
});

describe('audience rules', () => {
  it('summarises rules in words', () => {
    expect(rulesSummary({})).toBe('Every player');
    expect(rulesSummary({ platforms: ['android'], payer: true, level_completed: { min: 10 }, events: [{ event: 'Shop', missing: true }] }))
      .toBe('Android · has paid · level 10+ · never sent Shop');
  });
  it('turns the shared rule rows into event conditions and back', () => {
    const rows = [
      { event: 'AD_ANALYSIS', param: 'FORMAT', op: 'eq', value: 'Rewarded, Interstitial', does: 'did' as const, min_count: 2, days: 7 },
      { event: 'Shop', param: '', op: 'eq', value: '', does: 'didnt' as const, min_count: 1, days: 30 },
    ];
    const { conditions, error } = toEventConditions(rows);
    expect(error).toBe('');
    expect(conditions).toEqual([{ event: 'AD_ANALYSIS', param: 'FORMAT', values: ['Rewarded', 'Interstitial'], op: 'eq', missing: false, min_count: 2, days: 7 }, { event: 'Shop', missing: true, min_count: 1, days: 30 }]);
    expect(fromEventConditions(conditions)).toEqual(rows);
    expect(toEventConditions([{ ...rows[0]!, op: 'gt', value: '5' }]).conditions[0]).toMatchObject({ op: 'gt', value: '5' });
    expect(toEventConditions([{ ...rows[0]!, op: 'gt', value: 'high' }]).error).toMatch(/number/);
    expect(toEventConditions([{ ...rows[0]!, op: 'ne' }]).conditions[0]).toMatchObject({ op: 'neq', values: ['Rewarded', 'Interstitial'] });
    expect(toEventConditions([{ ...rows[0]!, value: ' ' }]).error).toMatch(/Give a value/);
  });
  it('fills defaults when reading rules saved before event counts and windows existed', () => {
    expect(fromEventConditions([{ event: 'Shop', missing: true }])).toEqual([
      { event: 'Shop', param: '', op: 'eq', value: '', does: 'didnt', min_count: 1, days: 30 },
    ]);
  });
});

describe('tests', () => {
  const base = { variants: [{ id: 'A', name: 'Now', values: {} }, { id: 'B', name: '60 s', values: { ad_interval: 60 } }], share_percent: 50, enrol: 'new' as const, goal: 'retention_d1' as const, guardrails: [{ metric: 'bad_exit_rate' as const, max_drop: 0.1 }] };
  it('summarises the choices of a test', () => {
    expect(testSummary(base)).toBe('ad_interval · 2 variants · 50% of new players · goal: Day-1 retention · 1 safety check');
  });
  it('says whether players who buy are in a test', () => {
    const buyers = { rules: { payer: true } };
    expect(buyersWords({}, undefined, true)).toBe('Kept out');
    expect(buyersWords({ include_buyers: true }, undefined, true)).toBe('Included');
    expect(buyersWords({}, undefined, false)).toBe('Included');
    expect(buyersWords({}, buyers, true)).toBe('Only them');
    expect(buyersWords({ include_buyers: true }, { rules: { payer: false } }, true)).toBe('Not in this audience');
    expect(testSummary({ ...base, include_buyers: true })).toContain('50% of new players · buyers included · goal');
  });
  it('says who a test reaches and what a goal figure is a share of', () => {
    expect(whoWords(50, null, 'all')).toBe('50% of players');
    expect(whoWords(10, null, 'new')).toBe('10% of new players');
    expect(whoWords(25, 'Low-end', 'new')).toBe('25% of new players in Low-end');
    expect(whoWords(25, 'Low-end', 'all')).toBe('25% of Low-end');
    expect(figureText('retention_d1', 0.352)).toBe('35.2% of players');
    expect(figureText('revenue_d1', 0.021)).toBe('$0.021');
    expect(figureText('retention_d1', null)).toBe('—');
  });
  it('groups tests by what they need next', () => {
    const make = (id: string, status: Experiment['status']) => ({ id, status }) as Experiment;
    const groups = groupTests([make('a', 'running'), make('b', 'paused'), make('c', 'ended'), make('d', 'draft'), make('e', 'decided'), make('f', 'finishing')]);
    expect(groups.running.map((t) => t.id)).toEqual(['a', 'b', 'f']);
    expect(groups.decide.map((t) => t.id)).toEqual(['c']);
    expect(groups.drafts.map((t) => t.id)).toEqual(['d']);
    expect(groups.past.map((t) => t.id)).toEqual(['e']);
  });
  it('counts whole days and words decisions', () => {
    expect(daysRunning('2026-11-01T00:00:00Z', '2026-11-08T12:00:00Z')).toBe(7);
    expect(daysRunning(null, null)).toBe(0);
    const names = { A: 'Now', B: '60 s' };
    expect(decisionWords({ outcome: 'shipped_to_audience', variant: 'B', audience_id: 'x', note: '', by: '', at: '' }, names, 'Low-end')).toBe('Shipped 60 s to Low-end.');
    expect(decisionWords({ outcome: 'kept_control', variant: 'A', audience_id: null, note: '', by: '', at: '' }, names)).toBe('Kept the current values (Now).');
    expect(effectsText({ revenue_d1: 0.11, retention_d1: -0.02 })).toBe('Revenue per player by day 1 +11%, Day-1 retention −2%');
  });
});
