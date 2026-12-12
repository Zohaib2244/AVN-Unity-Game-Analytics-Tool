import { describe, expect, it } from 'vitest';
import { buildEventChanges, byDay, byLine, noteMoment, shown, title, type Entry } from './model';

const build: Entry = { type: 'build', at: '2026-12-14T10:00:00Z', app_version: '1.4', build: '42', players: 1, notes: null, changes: [], built_at: null };
const config: Entry = { type: 'config', at: '2026-12-14T09:00:00Z', version: 3, actor: 'a@b.c', note: '', changes: [] };
const feature: Entry = { type: 'feature', at: '2026-12-10T09:00:00Z', on: true, actor: 'a@b.c' };
const dictionary: Entry = { type: 'dictionary', at: build.at, action: 'edited', actor: 'team@example.test', names: ['LEVEL_ANALYSIS'], more: 4 };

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
  it('shows dictionary actions and only builds with event changes under Events', () => {
    const added = { ...build, events_added: ['DAILY_CHALLENGE'] };
    const stopped = { ...build, events_stopped: ['TUTORIAL'] };
    const imported = { ...dictionary, action: 'import_undone' as const, names: [], more: 0 };
    const entries = [build, { ...build, events_added: [], events_stopped: [] }, dictionary, added, config, stopped, imported, feature];
    expect(shown(entries, 'event')).toEqual([dictionary, added, stopped, imported]);
    expect(shown(entries, 'build')).toEqual([build, entries[1], added, stopped]);
    expect(title(dictionary)).toBe('Dictionary edited');
    expect(title(imported)).toBe('Dictionary import undone');
    expect(byLine(dictionary)).toBe('team@example.test');
    expect(buildEventChanges(build)).toEqual([]);
    expect(buildEventChanges({ ...added, events_stopped: stopped.events_stopped })).toEqual([
      { label: 'New events', names: ['DAILY_CHALLENGE'] }, { label: 'Stopped', names: ['TUTORIAL'] },
    ]);
  });
  it('files a note at now for today and at midday otherwise', () => {
    const now = new Date(2026, 11, 12, 18, 30);
    expect(noteMoment('2026-12-12', now)).toBe(now.toISOString());
    expect(new Date(noteMoment('2026-12-01', now)).getHours()).toBe(12);
  });
});
