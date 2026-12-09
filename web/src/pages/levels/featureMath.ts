// "Occurrence of X" and "Drop by X" on the Levels page: pure helpers over /insights/levels/features.
import type { LevelFeatureColumns, LevelFeatureKind, LevelFeatureRow, LevelFeatures, LevelThing } from '@/lib/types';

/** The rows of the columns the server sends (a game with thousands of levels repeated every field name per level). */
export function fromColumns(data: LevelFeatureColumns): LevelFeatures {
  const { columns } = data;
  const levels: LevelFeatureRow[] = columns.level.map((level, index) => ({
    level, ...(columns.to?.[index] == null ? {} : { to: columns.to[index]! }), started: columns.started[index]!, dropped: columns.dropped[index]!, left_session: columns.left_session[index]!,
    drop_available: columns.drop_available[index]!, low_sample: columns.low_sample[index]!, things: {},
  }));
  for (const [kind, values] of Object.entries(data.things) as Array<[LevelFeatureKind, Record<string, Array<[number, number, number, number, number, number]>>]>) {
    for (const [value, counts] of Object.entries(values)) {
      for (const [index, players, times, dropped, left_session, right_after] of counts) {
        (levels[index]!.things[kind] ??= {})[value] = { players, times, dropped, left_session, right_after };
      }
    }
  }
  return { levels, kinds: data.kinds, context: data.context };
}

export type FeatureMode = 'occurrence' | 'drop';
export type FeatureSubject = 'ads' | 'powerups' | 'fails';
export type AdSplit = 'format' | 'placement';
/** What counts as leaving: never starting the next level, or ending that session. */
export type DropBasis = 'next' | 'session';

export type FeaturePrefs = { mode: FeatureMode; subject: FeatureSubject; split: AdSplit; basis: DropBasis; value: string };
export const DEFAULT_FEATURE_PREFS: FeaturePrefs = { mode: 'occurrence', subject: 'ads', split: 'format', basis: 'next', value: '' };

export const SUBJECTS: Record<FeatureSubject, string> = { ads: 'Ads', powerups: 'Powerups', fails: 'Fail reasons' };
export const SPLITS: Record<AdSplit, string> = { format: 'Format', placement: 'Placement' };
export const BASES: Record<DropBasis, string> = { next: 'Stopped playing for good', session: 'Ended that session' };

const SUBJECTS_LIST = Object.keys(SUBJECTS) as FeatureSubject[];
const BASES_LIST = Object.keys(BASES) as DropBasis[];
export function cleanFeaturePrefs(raw: Partial<FeaturePrefs> | null | undefined): FeaturePrefs {
  const value = raw ?? {};
  return {
    mode: value.mode === 'drop' ? 'drop' : 'occurrence',
    subject: SUBJECTS_LIST.includes(value.subject as FeatureSubject) ? value.subject as FeatureSubject : 'ads',
    split: value.split === 'placement' ? 'placement' : 'format',
    basis: BASES_LIST.includes(value.basis as DropBasis) ? value.basis as DropBasis : 'next',
    value: typeof value.value === 'string' ? value.value : '',
  };
}

export const kindOf = (subject: FeatureSubject, split: AdSplit): LevelFeatureKind =>
  subject === 'ads' ? (split === 'placement' ? 'ad_placement' : 'ads') : subject === 'powerups' ? 'powerups' : 'fails';

/** "level_complete_x2" -> "Level complete x2"; names that are already words stay as they are. */
export const valueLabel = (value: string): string => (/^[a-z0-9]+(_[a-z0-9]+)+$/.test(value) ? `${value[0]!.toUpperCase()}${value.slice(1).replace(/_/g, ' ')}` : value);

/** The values to show as columns: the commonest first, at most `limit`. */
export const topValues = (values: string[] | undefined, limit = 6): string[] => (values ?? []).slice(0, limit);

const share = (part: number, whole: number): number | null => (whole > 0 ? (100 * part) / whole : null);

/** How many of the level's starters met this, and how often per player who did. */
export function occurrence(row: LevelFeatureRow, kind: LevelFeatureKind, value: string): { players: number; share: number | null; perPlayer: number | null } {
  const thing = row.things[kind]?.[value];
  if (!thing) return { players: 0, share: row.started ? 0 : null, perPlayer: null };
  return { players: thing.players, share: share(thing.players, row.started), perPlayer: thing.players ? thing.times / thing.players : null };
}

export type DropSide = { with: number | null; without: number | null; difference: number | null };
/** Drop among players who met this against players who didn't, in percentage points. */
export function dropSide(row: LevelFeatureRow, thing: LevelThing | undefined, basis: 'next' | 'session'): DropSide {
  const total = basis === 'next' ? row.dropped : row.left_session;
  const mine = !thing ? 0 : basis === 'next' ? thing.dropped : thing.left_session;
  const players = thing?.players ?? 0;
  const withThing = share(mine, players);
  const without = share(total - mine, row.started - players);
  return { with: withThing, without, difference: withThing != null && without != null ? withThing - without : null };
}

export type DropCells = { starters: number; thing: LevelThing | undefined; overall: Record<'next' | 'session', number | null>; sides: Record<'next' | 'session', DropSide>; rightAfter: { count: number; ofDrops: number | null } };
export function dropCells(row: LevelFeatureRow, kind: LevelFeatureKind, value: string): DropCells {
  const thing = row.things[kind]?.[value];
  return {
    starters: row.started,
    thing,
    overall: { next: row.drop_available ? share(row.dropped, row.started) : null, session: share(row.left_session, row.started) },
    sides: { next: dropSide(row, thing, 'next'), session: dropSide(row, thing, 'session') },
    rightAfter: { count: thing?.right_after ?? 0, ofDrops: row.dropped > 0 && thing ? share(thing.right_after, row.dropped) : null },
  };
}

/** The level rows that have anything to show for this kind (levels where it never happened are left out of Drop by). */
export const rowsWith = (rows: LevelFeatureRow[], kind: LevelFeatureKind, value: string | null): LevelFeatureRow[] =>
  rows.filter((row) => (value == null ? Object.keys(row.things[kind] ?? {}).length > 0 : Boolean(row.things[kind]?.[value])));

/** Which value Drop by shows: the chosen one when it exists, else the commonest. */
export const chosenValue = (values: string[] | undefined, wanted: string): string => ((values ?? []).includes(wanted) ? wanted : (values ?? [])[0] ?? '');

/** Levels with fewer players on either side than this are too few to read a gap from. */
export const MIN_SIDE = 30;
export type DropLevel = { level: number; to?: number; started: number; met: number; withRate: number | null; withoutRate: number | null; gap: number | null; reliable: boolean; lowSample: boolean };
/** One row per level for the table: who met it, how many of each side left, and whether the gap can be trusted. */
export function dropLevels(rows: LevelFeatureRow[], kind: LevelFeatureKind, value: string, basis: DropBasis): DropLevel[] {
  return rows.map((row) => {
    const thing = row.things[kind]?.[value];
    const met = thing?.players ?? 0;
    const side = dropSide(row, thing, basis);
    // Leaving 100 levels is not leaving one: a range of grouped levels has no rates or gap to set beside a level's.
    const usable = row.to == null && (basis === 'session' || row.drop_available);
    const reliable = usable && !row.low_sample && met >= MIN_SIDE && row.started - met >= MIN_SIDE && side.difference != null;
    return { level: row.level, ...(row.to == null ? {} : { to: row.to }), started: row.started, met, withRate: usable ? side.with : null, withoutRate: usable ? side.without : null, gap: usable ? side.difference : null, reliable, lowSample: row.low_sample || met < 10 };
  });
}

export type DropSummary = { levels: number; met: number; metLeft: number; notMet: number; notMetLeft: number; withRate: number | null; withoutRate: number | null; gap: number | null; higher: DropLevel[]; lower: DropLevel[] };
/** Across the levels with enough players on both sides: how often each side left, and the levels where the gap is biggest either way. A range of grouped levels is not one level, so it is left out of the sentence. */
export function dropSummary(rows: LevelFeatureRow[], kind: LevelFeatureKind, value: string, basis: DropBasis, top = 3): DropSummary {
  const levels = dropLevels(rows, kind, value, basis).filter((item) => item.reliable && item.to == null);
  let met = 0; let metLeft = 0; let notMet = 0; let notMetLeft = 0;
  for (const level of levels) {
    const row = rows.find((item) => item.level === level.level && item.to == null)!;
    const thing = row.things[kind]?.[value];
    const total = basis === 'next' ? row.dropped : row.left_session;
    const mine = !thing ? 0 : basis === 'next' ? thing.dropped : thing.left_session;
    met += level.met; metLeft += mine; notMet += row.started - level.met; notMetLeft += total - mine;
  }
  const withRate = share(metLeft, met); const withoutRate = share(notMetLeft, notMet);
  const byGap = [...levels].sort((a, b) => (b.gap ?? 0) - (a.gap ?? 0));
  return {
    levels: levels.length, met, metLeft, notMet, notMetLeft, withRate, withoutRate,
    gap: withRate != null && withoutRate != null ? withRate - withoutRate : null,
    higher: byGap.filter((item) => (item.gap ?? 0) >= 2).slice(0, top),
    lower: byGap.filter((item) => (item.gap ?? 0) <= -2).reverse().slice(0, top),
  };
}
