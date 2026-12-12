import { describe, expect, it } from 'vitest';
import { byDay, byLine, noteMoment, shown, title, type Entry } from './model';

const build: Entry = { type: 'build', at: '2026-12-14T10:00:00Z', app_version: '1.4', build: '42', players: 1, notes: null, changes: [], built_at: null };
const config: Entry = { type: 'config', at: '2026-12-14T09:00:00Z', version: 3, actor: 'a@b.c', note: '', changes: [] };
const feature: Entry = { type: 'feature', at: '2026-12-10T09:00:00Z', on: true, actor: 'a@b.c' };

describe('history entries', () => {
  it('names each kind in plain words', () => {
    expect(title(build)).toBe('Version 1.4 (42)');
    expect(title(config)).toBe('Config version 3');
    expect(title({ ...config, paused: true })).toBe('Config paused');
    expect(title(feature)).toBe('Remote Config turned on');
    expect(byLine(build)).toBe('1 player');
    expect(byLine({ ...build, players: 0 })).toBe('Not seen in play yet');
  });
  it('filters, keeping the feature switch with config, and groups by day', () => {
    expect(shown([build, config, feature], 'config')).toEqual([config, feature]);
    expect(byDay([build, config, feature]).map((day) => day.entries.length)).toEqual([2, 1]);
  });
  it('files a note at now for today and at midday otherwise', () => {
    const now = new Date(2026, 11, 12, 18, 30);
    expect(noteMoment('2026-12-12', now)).toBe(now.toISOString());
    expect(new Date(noteMoment('2026-12-01', now)).getHours()).toBe(12);
  });
});
