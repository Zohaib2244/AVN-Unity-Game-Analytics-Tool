import { describe, expect, it } from 'vitest';
import { sortVariables, sourceCount, type DeliveryVariable } from './deliveryModel';

const rows: DeliveryVariable[] = [
  { key: 'zeta', type: 'int', fetches: 4, players: 3, value_mix: {}, last_published_change: null },
  { key: 'alpha', type: 'bool', fetches: 9, players: 6, value_mix: {}, last_published_change: { version: 2, at: '' } },
];

describe('delivery model', () => {
  it('sorts every variable column in either direction without mutating the response', () => {
    expect(sortVariables(rows, 'fetches', true).map((item) => item.key)).toEqual(['alpha', 'zeta']);
    expect(sortVariables(rows, 'key', false).map((item) => item.key)).toEqual(['alpha', 'zeta']);
    expect(sortVariables(rows, 'latest', false).map((item) => item.key)).toEqual(['zeta', 'alpha']);
    expect(rows.map((item) => item.key)).toEqual(['zeta', 'alpha']);
  });

  it('combines the counts for a source across its individual override or test arms', () => {
    expect(sourceCount({ default: 4, 'override:o1': 3, 'override:o2': 5, 'test:t1:B': 2 }, 'override')).toBe(8);
    expect(sourceCount({ default: 4, 'override:o1': 3, 'override:o2': 5, 'test:t1:B': 2 }, 'test')).toBe(2);
  });
});
