// What the Retention page says about one day-N figure: a share when enough players stand behind it,
// the two counts when they don't, and nothing when nobody has had that many days yet.
import { number, percentFixed as percent } from '@/lib/format';
import type { RetentionCohort, RetentionResult, RetentionShare } from '@/lib/types';

/** The three figures at the top. */
export const HEADLINE_DAYS = [1, 3, 7] as const;

export type Figure = { value: string; note: string; few: boolean };

export function figure(share: RetentionShare | undefined, minimum: number, day: number): Figure {
  if (!share?.cohort_players) return { value: '—', note: `No player has had ${day} full day${day === 1 ? '' : 's'} yet`, few: true };
  const counts = `${number(share.players)} of ${number(share.cohort_players)}`;
  if (share.cohort_players < minimum) return { value: counts, note: 'Too few players for a share', few: true };
  return { value: percent(share.percent ?? 0), note: `${counts} players`, few: false };
}

export type Cell = { kind: 'waiting' } | { kind: 'few' | 'share'; text: string; heat: number; title: string };

export function cell(cohort: RetentionCohort, day: number, minimum: number): Cell {
  const back = cohort.retained[String(day)];
  if (!back) return { kind: 'waiting' };
  const counts = `${number(back.players)} of ${number(cohort.players)}`;
  const title = `${counts} came back on day ${day}`;
  if (cohort.players < minimum) return { kind: 'few', text: counts, heat: 0, title: `${title} · too few players for a share` };
  // Day-1 shares rarely pass 45%, so the tint reaches full strength there instead of at 100%.
  return { kind: 'share', text: percent(back.percent), heat: Math.min(1, back.percent / 45), title };
}

/** The day columns at least one cohort has reached. */
export const reachedDays = (result: RetentionResult): number[] => result.days.filter((day) => result.cohorts.some((cohort) => cohort.retained[String(day)]));
