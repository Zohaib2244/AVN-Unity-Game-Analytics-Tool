import { describe, expect, it } from 'vitest';
import { checkedDay, databaseBytes, dataDays, growthText, minutesText, untilFull, warningCount, warningLines, type Database } from './model';

describe('database health', () => {
  it('writes bytes the way the rest of the app does, with signed growth', () => {
    expect(databaseBytes(null)).toBe('—');
    expect(databaseBytes(0)).toBe('0 B');
    expect(databaseBytes(1024 ** 3)).toBe('1.0 GB');
    expect(growthText(1024 ** 2 * 1.5)).toBe('+1.5 MB');
    expect(growthText(-500)).toBe('−500 B');
  });

  it('says over a year instead of a precise far-off forecast, whole days below', () => {
    expect(untilFull(39977.3)).toBe('Over a year until full');
    expect(untilFull(365)).toBe('365 days until full');
    expect(untilFull(12.8)).toBe('12 days until full');
    expect(untilFull(1.2)).toBe('1 day until full');
    expect(untilFull(0.05)).toBe('Under a day until full');
    expect(untilFull(null)).toBe('No growth estimate');
  });

  it('counts UTC days of data inclusively', () => {
    const snapshot: NonNullable<Database['snapshot']> = {
      date: '2026-12-01', measured_at: '2026-12-01T12:00:00Z', free_bytes: 0,
      events_per_day: 10, oldest_server_ts: '2026-11-29T23:59:00Z',
      newest_server_ts: '2026-12-01T00:01:00Z', summary_lag: {}, last_full_checkpoint_at: null,
    };
    expect(dataDays(snapshot)).toBe(3);
    expect(dataDays({ ...snapshot, oldest_server_ts: snapshot.newest_server_ts })).toBe(1);
    expect(dataDays({ ...snapshot, newest_server_ts: null })).toBeNull();
  });

  it('names the day most games were checked once', () => {
    const at = (date: string | null) => ({ id: date ?? 'none', name: 'G', platform: 'ios', file_bytes: 1, wal_bytes: 0, history: [], growth_bytes_per_day: null, table_sizes: null,
      snapshot: date ? { date, measured_at: date, free_bytes: 0, events_per_day: null, oldest_server_ts: null, newest_server_ts: null, summary_lag: {}, last_full_checkpoint_at: null } : null }) as Database;
    expect(checkedDay([at('2026-12-02'), at('2026-12-01'), at('2026-12-02'), at(null)])).toBe('2026-12-02');
    expect(checkedDay([at(null)])).toBeNull();
  });

  it('writes one line per game, the server first', () => {
    const disk = { kind: 'disk', free_percent: 12.5 } as const;
    const wal = { kind: 'wal', game_id: 'g1', bytes: 2 * 1024 ** 3 } as const;
    const lag = { kind: 'lag', game_id: 'g1', summary: 'activity', minutes: 80 } as const;
    const totals = { kind: 'lag', game_id: 'g1', summary: 'event_stats', minutes: 2.7 } as const;
    const other = { kind: 'lag', game_id: 'g2', summary: 'event_stats', minutes: 0.2 } as const;
    const names = new Map([['g1', 'Example · Android'], ['g2', 'Other · iOS']]);
    expect(warningLines([disk, wal, lag, totals, other], names).map((line) => line.text)).toEqual([
      'Server disk is low (12.5% free)',
      'Example · Android: large WAL (2.0 GB); Activity 80 min, Event totals 2.7 min behind',
      'Other · iOS: Event totals 0.2 min behind',
    ]);
    expect(warningCount([disk, wal, lag, other])).toBe(3);
    expect(warningCount([])).toBe(0);
    expect(minutesText(80.4)).toBe('80 min');
  });
});
