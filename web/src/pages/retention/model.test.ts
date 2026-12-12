import type { RetentionCohort, RetentionResult } from '@/lib/types';
import { cell, figure, reachedDays } from './model';

const cohort = (players: number, day1: number | null): RetentionCohort => ({
  day: '2026-01-01', players, low_sample: false,
  retained: { '1': day1 === null ? null : { players: day1, percent: Math.round((1000 * day1) / players) / 10 }, '7': null },
});

describe('retention figures', () => {
  it('gives a share only when enough players stand behind it', () => {
    expect(figure({ players: 265, cohort_players: 2062, percent: 12.9 }, 100, 1)).toEqual({ value: '12.9%', note: '265 of 2,062 players', few: false });
    expect(figure({ players: 3, cohort_players: 29, percent: 10.3 }, 100, 1)).toEqual({ value: '3 of 29', note: 'Too few players for a share', few: true });
    expect(figure({ players: 0, cohort_players: 0, percent: null }, 100, 7).note).toBe('No player has had 7 full days yet');
  });

  it('shows counts with no tint for a small day, and nothing for a day not reached', () => {
    expect(cell(cohort(29, 3), 1, 30)).toMatchObject({ kind: 'few', text: '3 of 29', heat: 0 });
    expect(cell(cohort(200, 30), 1, 30)).toMatchObject({ kind: 'share', text: '15.0%' });
    expect(cell(cohort(200, 30), 7, 30)).toEqual({ kind: 'waiting' });
  });

  it('keeps only the day columns somebody has reached', () => {
    const result = { days: [1, 7], cohorts: [cohort(50, 5)] } as unknown as RetentionResult;
    expect(reachedDays(result)).toEqual([1]);
  });
});
