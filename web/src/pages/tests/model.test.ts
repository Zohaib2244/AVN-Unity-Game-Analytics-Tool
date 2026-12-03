import { describe, expect, it } from 'vitest';
import type { Variable } from '../experiments/types';
import { addVariant, blankDraft, draftFromTest, firstError, stepError, testBody, type TestDraft } from './model';

const variables = [{ key: 'ad_interval', type: 'int', default: 90, min: 30, max: 180, allowed: null } as Variable];

describe('the new test draft', () => {
  const ready: TestDraft = { ...blankDraft(), name: 'Shorter ads', keys: ['ad_interval'], variants: [{ id: 'A', name: 'Current values', texts: {} }, { id: 'B', name: '60 s', texts: { ad_interval: '60' } }] };
  it('checks each step', () => {
    expect(stepError(blankDraft(), 0, variables)).toBe('Give the test a name.');
    expect(stepError({ ...ready, variants: [ready.variants[0]!, { ...ready.variants[1]!, texts: { ad_interval: '10' } }] }, 0, variables)).toBe('60 s, ad_interval: Below the minimum 30.');
    expect(stepError(ready, 0, variables)).toBe('');
    expect(stepError({ ...ready, share: '0' }, 1, variables)).toMatch(/share/);
    expect(stepError({ ...ready, guards: [{ metric: 'retention_d1', drop: '10' }] }, 2, variables)).toBe('The goal can’t also be a safety check.');
    expect(stepError({ ...ready, minDays: '9', maxDays: '3' }, 2, variables)).toMatch(/shorter/);
    expect(firstError(ready, variables)).toBe(-1);
  });
  it('builds the body the server takes and reads it back', () => {
    const body = testBody(ready, variables);
    expect(body.variants).toEqual([{ id: 'A', name: 'Current values', values: {} }, { id: 'B', name: '60 s', values: { ad_interval: 60 } }]);
    expect(body.guardrails).toEqual([{ metric: 'bad_exit_rate', max_drop: 0.1 }]);
    expect(body.audience_id).toBeNull();
    const back = draftFromTest(body, variables);
    expect(back.keys).toEqual(['ad_interval']);
    expect(back.variants[1]!.texts).toEqual({ ad_interval: '60' });
    expect(back.guards).toEqual([{ metric: 'bad_exit_rate', drop: '10' }]);
  });
  it('adds variants up to five', () => {
    let draft = blankDraft();
    for (let i = 0; i < 5; i++) draft = addVariant(draft);
    expect(draft.variants.map((variant) => variant.id)).toEqual(['A', 'B', 'C', 'D', 'E']);
  });
});
