// The sums behind the Overview's four headline numbers and the release marks on its chart.
import { addDays, daysBetween } from '@/lib/format';
import type { DayRange } from '@/lib/filters';
import type { DayPoint } from './maths';

/** The same number of days immediately before the range. */
export function previousRange(range: Pick<DayRange, 'from' | 'to'>): Pick<DayRange, 'from' | 'to'> {
  const length = daysBetween(range.from, range.to) + 1;
  return { from: addDays(range.from, -length), to: addDays(range.from, -1) };
}

/** The series from its first day with anything, so days before a game had data count for nothing. */
export function fromFirstData(series: DayPoint[]): DayPoint[] {
  const first = series.findIndex((point) => point.value > 0);
  return first < 0 ? [] : series.slice(first);
}

export function dailyAverage(series: DayPoint[]): number | null {
  const days = fromFirstData(series);
  return days.length ? days.reduce((sum, point) => sum + point.value, 0) / days.length : null;
}

export type Change = { direction: 'up' | 'down' | 'same'; amount: number };

/** The change against the period before, in percent; null when there is nothing to compare with. */
export function percentChange(current: number | null, previous: number | null): Change | null {
  if (current == null || !previous) return null;
  const amount = Math.round((1000 * (current - previous)) / previous) / 10;
  return { direction: amount > 0 ? 'up' : amount < 0 ? 'down' : 'same', amount: Math.abs(amount) };
}

/** The change between two percentages, in points. */
export function pointChange(current: number | null, previous: number | null): Change | null {
  if (current == null || previous == null) return null;
  const amount = Math.round((current - previous) * 10) / 10;
  return { direction: amount > 0 ? 'up' : amount < 0 ? 'down' : 'same', amount: Math.abs(amount) };
}

export type Release = { day: string; label: string };

/** One mark per day that had a release inside the range, naming its versions once each. */
export function releaseMarks(builds: Array<{ at: string; app_version: string }>, range: Pick<DayRange, 'from' | 'to'>): Release[] {
  const days = new Map<string, Set<string>>();
  for (const build of builds) {
    const day = new Date(build.at).toLocaleDateString('en-CA');
    if (day < range.from || day > range.to) continue;
    days.set(day, (days.get(day) ?? new Set()).add(build.app_version));
  }
  return [...days].sort(([a], [b]) => a.localeCompare(b)).map(([day, versions]) => {
    const names = [...versions].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
    return { day, label: names.length > 1 ? `v${names[names.length - 1]} +${names.length - 1}` : `v${names[0]}` };
  });
}
