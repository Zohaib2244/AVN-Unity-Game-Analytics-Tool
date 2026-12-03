import { describe, expect, it } from 'vitest';
import { newestFirst } from './VersionData';

const row = (app_version: string | number) => ({ app_version, events: 1, players: 1, first_seen: null, last_seen: null });

describe('newestFirst', () => {
  it('normalizes old numeric versions before sorting', () => {
    expect(newestFirst([7, '1.0', '1.1'].map(row)).map((r) => r.app_version)).toEqual(['7', '1.1', '1.0']);
  });

  it('puts the newest x.y.z first and odd versions last', () => {
    expect(newestFirst(['0.0.9', '2.3', '0.1.0', '0.0.10'].map(row)).map((r) => r.app_version)).toEqual(['0.1.0', '0.0.10', '0.0.9', '2.3']);
  });
});
