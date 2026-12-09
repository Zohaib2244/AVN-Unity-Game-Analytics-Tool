// Pure helpers of the Levels page: which group a level opens on, the "what they did last" text,
// the players-remaining curve and heat strip maths, sorting and paging of the level table.
import { duration, number, percent } from '@/lib/format';
import type { ActiveFilters } from '@/lib/filters';
import type { LevelLastEvent, LevelOverview, LevelPlayer, LevelRow } from '@/lib/types';
import { adLabel, reasonLabel } from '@/pages/sessions/model';

// Who is counted: everyone active in the dates, or new players within their first session.
export type LevelScope = 'all' | 'first_session';
export const LEVEL_SCOPES: Record<LevelScope, string> = { all: 'Everyone', first_session: 'New players · first session' };
export const isLevelScope = (value: unknown): value is LevelScope => value === 'all' || value === 'first_session';

// The players behind a level: where the drop splits, and who carried on.
export type LevelDrillGroup = 'left' | 'finished_stopped' | 'came_back_later' | 'straight_on' | 'failed_left' | 'failed_kept_playing';
export const LEVEL_DRILL_GROUPS: Array<[LevelDrillGroup, string]> = [['left', 'Quit during level'], ['finished_stopped', 'Quit after finishing'], ['came_back_later', 'Came back later'], ['straight_on', 'Reached next level'], ['failed_left', 'Failed, then quit'], ['failed_kept_playing', 'Failed, kept playing']];
/** Groups of players who carried on, so there is no “what they did last” for them. */
export const CARRIED_ON_GROUPS: LevelDrillGroup[] = ['straight_on', 'failed_kept_playing'];

export type LevelSort = 'level' | 'drop' | 'failquit' | 'completion' | 'tries' | 'time';
export const LEVEL_SORTS: LevelSort[] = ['level', 'drop', 'failquit', 'completion', 'tries', 'time'];
export type LevelPageSize = '25' | '50' | '100' | '200' | 'all';
export const LEVEL_PAGE_SIZES: LevelPageSize[] = ['25', '50', '100', '200', 'all'];
export type DrillSort = 'exit_at' | 'tries' | 'fails';
export const DRILL_PAGE = 50;

/** The sort, rows shown at a time (and loaded with each “Load more”) and scope of the level table, remembered per game (`avn-level-nav-<game>`). */
export type LevelNavigation = { sort: LevelSort; pageSize: LevelPageSize; scope: LevelScope; excludeReturners: boolean };
export const navigationKey = (game: { id: string }): string => `avn-level-nav-${game.id}`;
export function cleanNavigation(saved: Partial<Record<keyof LevelNavigation, unknown>> | null | undefined): LevelNavigation {
  const sort = saved?.sort; const pageSize = saved?.pageSize; const scope = saved?.scope;
  return {
    sort: LEVEL_SORTS.includes(sort as LevelSort) ? (sort as LevelSort) : 'level',
    pageSize: LEVEL_PAGE_SIZES.includes(pageSize as LevelPageSize) ? (pageSize as LevelPageSize) : '100',
    scope: isLevelScope(scope) ? scope : 'all',
    excludeReturners: saved?.excludeReturners === true,
  };
}

// The tab a level opens on: the bigger of its two kinds of drop, else who carried on.
export function levelDrillGroup(row: { transition?: Pick<LevelRow['transition'] & object, 'left' | 'finished_stopped' | 'straight_on' | 'came_back_later'> | null } | null | undefined): LevelDrillGroup {
  const value = row?.transition;
  if (!value) return 'left';
  if (value.left || value.finished_stopped) return value.finished_stopped > value.left ? 'finished_stopped' : 'left';
  if (value.straight_on) return 'straight_on';
  return value.came_back_later ? 'came_back_later' : 'left';
}

/* ─── "What they did last" ─── */
// One short label per player; hovering or clicking it opens the exact last event above it.
export const lastDidLabel = (row: Pick<LevelPlayer, 'last_action'>): string => row.last_action || '—';

/** What a player who came back did with the level afterwards. */
export const afterReturning = (row: Pick<LevelPlayer, 'passed' | 'reached_next'>, level: number): string => (row.reached_next ? `Reached level ${level + 1}` : row.passed ? `Passed level ${level}, then stopped` : `Hasn't passed level ${level}`);

export type LastDidLine = { label: string; body: string; mono?: boolean; before?: string };
export type LastDidDetails = { title: string; lines: LastDidLine[] };
// The popover's text: the last event sent in that session, when it came, and what they did right after the level.
export function lastDidDetails(row: Pick<LevelPlayer, 'last_action' | 'next_action'> & Partial<Pick<LevelPlayer, 'ending_known' | 'prev_exit_reason' | 'prev_exit_ad'>> & { last_event?: LevelLastEvent | null }, level: number): LastDidDetails {
  const last = row.last_event;
  const lines: LastDidLine[] = [];
  if (row.ending_known === false) lines.push({ label: 'Not the full story', body: 'The end of this session never reached the server. This is the last thing we heard from them.' });
  if (row.prev_exit_reason) lines.push({ label: 'How the app stopped', body: `${reasonLabel(row.prev_exit_reason)}${row.prev_exit_ad && !['None', 'unknown'].includes(row.prev_exit_ad) ? `, ${adLabel(row.prev_exit_ad)} open` : ''}` });
  if (last) {
    lines.push({ label: 'Last event in that session', body: last.text, mono: true, ...(last.after ? { before: `${duration(last.gap)} after ${last.after}` } : {}) });
    lines.push({ label: 'When', body: last.after_level == null ? `It was their last event on level ${level}` : `${duration(last.after_level)} after their last event on level ${level}` });
  }
  if (row.next_action && row.next_action !== row.last_action) lines.push({ label: `Right after level ${level}`, body: row.next_action });
  return { title: row.last_action || 'Unknown', lines };
}

/* ─── Sorting and paging the level table ─── */
export function sortLevels(levels: LevelRow[], sort: LevelSort): LevelRow[] {
  const list = [...levels];
  const keys: Record<Exclude<LevelSort, 'level'>, (row: LevelRow) => number> = {
    drop: (row) => -(row.transition?.drop_percent ?? -1), failquit: (row) => -(row.transition?.fail_drop_percent ?? -1), completion: (row) => row.completion ?? 101,
    tries: (row) => -(row.tries_per_player ?? -1), time: (row) => -(row.median_seconds ?? -1),
  };
  return sort === 'level' ? list : list.sort((a, b) => keys[sort](a) - keys[sort](b));
}
export const pageSizeOf = (pageSize: LevelPageSize, total: number): number => (pageSize === 'all' ? Math.max(1, total) : Number(pageSize));
export const fetchSizeOf = (pageSize: LevelPageSize): number => pageSize === 'all' ? 100 : Number(pageSize);
/** Only ask for pages in view and the one explicitly requested by Load more. */
export function levelPageOffsets(indices: number[], requested: number, size: number): number[] {
  return [...new Set([...indices, requested].map((index) => Math.floor(index / size) * size))].filter((offset) => offset > 0);
}
export const pageCount = (pageSize: LevelPageSize, total: number): number => Math.max(1, Math.ceil(total / pageSizeOf(pageSize, total)));
export const clampPage = (page: number, pageSize: LevelPageSize, total: number): number => Math.min(page, pageCount(pageSize, total) - 1);
/** The table shows the first `page + 1` steps of rows: “Load more” adds one step, and a jump loads up to the level. */
export const shownRows = (page: number, pageSize: LevelPageSize, total: number): number => Math.min(total, (clampPage(page, pageSize, total) + 1) * pageSizeOf(pageSize, total));
/** What the “Load more” button says: the next step, or only what is left when that is fewer; null once every row is shown. */
export function loadMoreLabel(page: number, pageSize: LevelPageSize, total: number): string | null {
  const left = total - shownRows(page, pageSize, total);
  if (left <= 0) return null;
  const step = pageSizeOf(pageSize, total);
  return left <= step ? `Load the last ${left.toLocaleString('en-US')}` : `Load ${step} more`;
}

/** "12" for a level, "10,000–10,999" for a range of levels the server grouped. */
export const levelLabel = (row: { level: number; to?: number }): string => (row.to == null ? String(row.level) : `${number(row.level)}–${number(row.to)}`);

/** The key numbers above the table: the largest drop, hardest and slowest level (small samples not ranked; a range of levels is not a level, so it is never named). */
export function levelHighlights<T extends LevelOverview>(all: T[]): { largestDrop: T | undefined; failQuit: T | undefined; hardest: T | undefined; slowest: T | undefined } {
  const levels = all.filter((row) => row.to == null);
  const largestDrop = levels.filter((row) => !row.low_sample && row.transition?.available).sort((a, b) => (b.transition!.drop_percent ?? 0) - (a.transition!.drop_percent ?? 0))[0];
  const failQuit = levels.filter((row) => !row.low_sample && row.transition?.fail_drop_percent != null).sort((a, b) => b.transition!.fail_drop_percent! - a.transition!.fail_drop_percent! || b.transition!.failed_left - a.transition!.failed_left)[0];
  const hardest = levels.filter((row) => !row.low_sample).sort((a, b) => (a.completion ?? 100) - (b.completion ?? 100))[0];
  const slowest = levels.filter((row) => row.median_seconds != null).sort((a, b) => b.median_seconds! - a.median_seconds!)[0];
  return { largestDrop, failQuit, hardest, slowest };
}

/* ─── Levels at a glance: players remaining by level and a heat strip ─── */
export type CurvePoint = { level: number; to?: number; started: number; drop: number | null; x: number; y: number; big: boolean; flag: string | null; axis: boolean };
export type HeatCell = { level: number; bucket: number; title: string };
export type LevelCurve = {
  width: number; height: number; left: number; right: number;
  line: string; area: string; ticks: Array<{ value: number; y: number }>; points: CurvePoint[];
  steepest: number[]; heat: HeatCell[]; summary: string;
};
/** The drop to the next level that counts for the picture: only levels with enough players and a next level (never a range: leaving 100 levels is not leaving one). */
export const levelDrop = (row: Pick<LevelOverview, 'transition' | 'low_sample' | 'to'>): number | null => (row.transition?.available && !row.low_sample && row.to == null ? row.transition.drop_percent : null);

/** The levels the chart zooms to: from and to level numbers, inclusive. */
export type LevelWindow = { from: number; to: number };
/** The rows inside the window; the whole list when there is none or the window holds fewer than three levels. */
export function zoomedLevels<T extends LevelOverview>(levels: T[], window: LevelWindow | null): T[] {
  if (!window) return levels;
  const inside = levels.filter((row) => row.level >= window.from && row.level <= window.to);
  return inside.length >= 3 ? inside : levels;
}
/**
 * The window one step in (half of the levels shown, around their middle) or out (twice as many). Out that
 * reaches every level is no window (null).
 */
export function zoomWindow(levels: LevelOverview[], from: number, to: number, direction: 'in' | 'out'): LevelWindow | null {
  const all = levels.map((row) => row.level).sort((a, b) => a - b);
  const shown = all.filter((level) => level >= from && level <= to);
  if (!shown.length) return null;
  const size = direction === 'in' ? Math.max(5, Math.ceil(shown.length / 2)) : shown.length * 2;
  if (size >= all.length) return null;
  const middle = Math.round((shown.length - 1) / 2);
  const start = Math.max(0, Math.min(all.length - size, all.indexOf(shown[middle]!) - Math.floor(size / 2)));
  return { from: all[start]!, to: all[start + size - 1]! };
}

// The curve (the two steepest drops marked) and one heat cell per level, h0 (no next level) to h6 (the biggest drop).
export function levelCurve(levels: LevelOverview[]): LevelCurve | null {
  const rows = levels.filter((row) => row.started != null);
  if (rows.length < 2) return null;
  const width = 800, height = 190, left = 40, right = 12, top = 18, bottom = 24;
  const peak = Math.max(1, ...rows.map((row) => row.started));
  const x = (index: number) => left + (index / (rows.length - 1)) * (width - left - right);
  const y = (value: number) => top + (height - top - bottom) * (1 - value / peak);
  const steepest = rows.filter((row) => levelDrop(row) != null).sort((a, b) => levelDrop(b)! - levelDrop(a)!).slice(0, 2).map((row) => row.level);
  const line = rows.map((row, index) => `${index ? 'L' : 'M'}${x(index).toFixed(1)} ${y(row.started).toFixed(1)}`).join(' ');
  const every = Math.ceil(rows.length / 12);
  const ticks = [0, Math.round(peak / 2), peak].filter((value, index, list) => list.indexOf(value) === index).map((value) => ({ value, y: y(value) }));
  const maxDrop = Math.max(1, ...rows.map((row) => levelDrop(row) ?? 0));
  const first = rows[0]!; const last = rows[rows.length - 1]!;
  const summary = `Players remaining by level, from ${number(first.started)} at level ${levelLabel(first)} to ${number(last.started)} at level ${levelLabel(last)}${steepest.length ? `. Steepest drops after level ${steepest.join(' and ')}` : ''}.`;
  const points = rows.map((row, index) => {
    const big = steepest.includes(row.level);
    return { level: row.level, ...(row.to == null ? {} : { to: row.to }), started: row.started, drop: levelDrop(row), x: Number(x(index).toFixed(1)), y: Number(y(row.started).toFixed(1)), big, flag: big ? `L${row.level} −${Math.round(levelDrop(row)!)}%` : null, axis: index === rows.length - 1 || (index % every === 0 && rows.length - 1 - index >= every) };
  });
  const heat = rows.map((row) => {
    const drop = levelDrop(row);
    return { level: row.level, bucket: drop == null ? 0 : Math.max(1, Math.ceil((drop / maxDrop) * 6)), title: `${row.to == null ? 'Level' : 'Levels'} ${levelLabel(row)} · ${number(row.started)} ${row.started === 1 ? 'player' : 'players'} · ${drop == null ? (row.to == null ? 'no next level yet' : 'levels grouped') : `${percent(drop)} did not start the next`}` };
  });
  return { width, height, left, right, line, area: `${line} L${x(rows.length - 1)} ${y(0)} L${x(0)} ${y(0)}Z`, ticks, points, steepest, heat, summary };
}

/* ─── The level table's note ─── */
/** The line under "Level by level": what is counted for these players. */
export function levelsNote(scope: LevelScope): string {
  return (scope === 'first_session' ? 'New players only, within their first session. A drop is a first session that ended on the level.' : 'Counted from level start, complete, fail and restart events.') + ' Click a level to see the players behind it.';
}

/* ─── Compare releases ─── */
export type ReleasePrefs = { releaseA?: string; releaseB?: string };
/** Saved on this device as `avn-level-views-<game>[name]`: the filters, the remembered releases and the table settings. */
export type SavedLevelView = { filters: ActiveFilters; tools: ReleasePrefs; sort?: string; pageSize?: string; scope?: string; excludeReturners?: boolean };

/** The releases to pick from, newest first (numeric-aware, so 1.10 comes after 1.9). */
export function releaseChoices(versions: string[]): string[] {
  return [...versions].sort((first, second) => second.localeCompare(first, undefined, { numeric: true }));
}

/** The two releases compared: the remembered ones when still available, else the second newest (A) and the newest (B). Null when fewer than two. */
export function pickReleases(choices: string[], saved: ReleasePrefs): { a: string; b: string } | null {
  if (choices.length < 2) return null;
  return {
    a: saved.releaseA && choices.includes(saved.releaseA) ? saved.releaseA : choices[1]!,
    b: saved.releaseB && choices.includes(saved.releaseB) ? saved.releaseB : choices[0]!,
  };
}

/** "27.4% · 120" for a row's drop, or — when the next level has no data. */
export function dropText(row: LevelOverview | undefined): string {
  return row?.transition?.drop_percent == null ? '—' : `${percent(row.transition.drop_percent)} · ${number(row.transition.total_drop)}${row.low_sample ? ' · small sample' : ''}`;
}

/** The change in drop from release A to B, in percentage points (one decimal), or null when either side has no drop. */
export function dropChange(first: LevelOverview | undefined, second: LevelOverview | undefined): number | null {
  const before = first?.transition?.drop_percent;
  const after = second?.transition?.drop_percent;
  return before == null || after == null ? null : Math.round((after - before) * 10) / 10;
}

/** The text and tone of the "Drop change · B vs A" cell. Small samples are muted, never red or green. */
export function dropChangeLabel(change: number | null, small: boolean): { tone: 'muted' | 'loss' | 'gain'; text: string } {
  if (change == null) return { tone: 'muted', text: 'Not comparable' };
  const tone = small ? 'muted' : change > 0 ? 'loss' : change < 0 ? 'gain' : 'muted';
  const sign = change > 0 ? '↑ +' : change < 0 ? '↓ −' : '';
  const word = change > 0 ? 'more drop' : change < 0 ? 'less drop' : 'unchanged';
  return { tone, text: `${sign}${Math.abs(change)} pp · ${word}${small ? ' · small sample' : ''}` };
}
