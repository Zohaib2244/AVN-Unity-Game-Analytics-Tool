import { describe, expect, it } from 'vitest';
import { buildEventChanges, byLine, lines, noteMoment, releaseAt, releases, title, type Entry } from './model';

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
  it('groups everything under the version that was the newest when it happened', () => {
    const older = { ...build, app_version: '1.2', build: '', at: '2026-12-12T00:00:00Z' };
    const finding: Entry = { type: 'note', at: '2026-12-14T11:00:00Z', id: 'n', kind: 'finding', title: 'Level 9 is hard', details: '', actor: 'a@b.c' };
    const grouped = releases([finding, older, config, feature, build]);
    expect(grouped.releases.map((item) => [item.key, item.until, item.findings.length, item.others])).toEqual([
      ['1.4+42', null, 1, []],
      ['1.2', build.at, 0, [config]],
    ]);
    expect(grouped.before).toEqual([feature]);
    expect([releaseAt(grouped.releases, finding.at), releaseAt(grouped.releases, older.at), releaseAt(grouped.releases, feature.at)]).toEqual(['1.4+42', '1.2', null]);
    expect(releases([config])).toEqual({ releases: [], before: [config] });
  });
  it('does not repeat a test the publish note already names', () => {
    const changes = [{ what: 'test started', key: 'e1', name: 'Longer wait' }, { what: 'test ended', key: 'e2', name: 'Old price' }, { what: 'test paused', key: 'e3', name: null }];
    expect(lines({ ...config, note: 'Test Longer wait started', changes })).toEqual(['Test “Old price” ended', 'A test paused']);
  });
  it('words dictionary actions and the events a build added or stopped', () => {
    const added = { ...build, events_added: ['DAILY_CHALLENGE'] };
    expect(title(dictionary)).toBe('Dictionary edited');
    expect(title({ ...dictionary, action: 'import_undone' as const })).toBe('Dictionary import undone');
    expect(byLine(dictionary)).toBe('team@example.test');
    expect(buildEventChanges(build)).toEqual([]);
    expect(buildEventChanges({ ...added, events_stopped: ['TUTORIAL'] })).toEqual([
      { label: 'New events', names: ['DAILY_CHALLENGE'] }, { label: 'Stopped', names: ['TUTORIAL'] },
    ]);
  });
  it('files a note at now for today and at midday otherwise', () => {
    const now = new Date(2026, 11, 12, 18, 30);
    expect(noteMoment('2026-12-12', now)).toBe(now.toISOString());
    expect(new Date(noteMoment('2026-12-01', now)).getHours()).toBe(12);
  });
});
