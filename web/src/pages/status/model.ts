import { useRead } from '@/api';
import { POLL_MS } from '@/app/live';
import { daysBetween, fileSize, number, plural, platformLabel, propertyLabel } from '@/lib/format';

export type Lag = { facts: number; minutes: number | null; enabled: boolean };
type Sample = {
  date: string;
  measured_at: string;
  free_bytes: number;
  events_per_day: number | null;
  oldest_server_ts: string | null;
  newest_server_ts: string | null;
  summary_lag: Record<string, Lag>;
  last_full_checkpoint_at: string | null;
};

export type Database = {
  id: string;
  name: string;
  platform: string;
  file_bytes: number | null;
  wal_bytes: number | null;
  snapshot: Sample | null;
  history: Array<{ date: string; bytes: number }>;
  growth_bytes_per_day: number | null;
  table_sizes: Record<string, number> | null;
  retention?: {
    days: number; last_month: string | null; rows_deleted: number; reason: string | null;
    history_from?: string; problems?: Record<string, string>;
  };
};

export type HealthWarning =
  | { kind: 'disk'; free_percent: number }
  | { kind: 'wal'; game_id: string; bytes: number }
  | { kind: 'lag'; game_id: string; summary: string; minutes: number };

export type DatabaseHealth = {
  now: string;
  disk: { free_bytes: number; total_bytes: number; days_until_full: number | null };
  memory: { available_bytes: number; total_bytes: number } | null;
  load: [number, number, number] | null;
  worker: {
    state: 'running' | 'catching_up' | 'starting' | 'stopping' | 'stopped' | 'unavailable';
    job: string | null;
    game_id: string | null;
    job_age_seconds: number | null;
  };
  games: Database[];
  archive_directory_missing?: boolean;
  archive_directory_reason?: string | null;
  warnings: HealthWarning[];
};

/** `background`: read only for the Games cards' warning chips, which is not looking at Databases (Usage). */
export function useDatabaseHealth(admin: boolean, background = false) {
  return useRead<DatabaseHealth>(admin ? '/v1/db-health' : null, {
    background,
    refetchInterval: POLL_MS,
    refetchOnWindowFocus: 'always',
  });
}

export const decimal = (value: number): string => new Intl.NumberFormat(undefined, {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
}).format(value);

/** Bytes in the one form the whole app uses (lib/format `fileSize`), `—` when unknown. */
export const databaseBytes = (value: number | null): string => value === null ? '—' : fileSize(value);

/** "Over a year" past 365 days, whole days below, so a slow-growing disk never reads like a precise forecast. */
export function untilFull(days: number | null): string {
  if (days === null) return 'No growth estimate';
  if (days > 365) return 'Over a year until full';
  if (days < 1) return 'Under a day until full';
  return `${plural(Math.floor(days), 'day')} until full`;
}

export function growthText(bytes: number | null): string {
  if (bytes === null) return '—';
  return `${bytes > 0 ? '+' : bytes < 0 ? '−' : ''}${databaseBytes(bytes)}`;
}

export function dataDays(snapshot: Sample | null): number | null {
  if (!snapshot?.oldest_server_ts || !snapshot.newest_server_ts) return null;
  const elapsed = daysBetween(snapshot.oldest_server_ts.slice(0, 10), snapshot.newest_server_ts.slice(0, 10));
  return elapsed >= 0 ? elapsed + 1 : null;
}

export const summaryName = (name: string): string => name === 'event_stats' ? 'Event totals' : propertyLabel(name);

/** Minutes behind: one decimal under ten minutes, whole minutes above. */
export const minutesText = (minutes: number): string => `${minutes < 10 ? decimal(minutes) : number(Math.round(minutes))} min`;

export type WarningLine = { key: string; gameId: string | null; text: string };

/** One line for the server, then one line per game with everything that game is warned about. */
export function warningLines(warnings: HealthWarning[], names: Map<string, string>): WarningLine[] {
  const lines: WarningLine[] = [];
  const games = new Map<string, { wal?: number; lags: string[] }>();
  for (const warning of warnings) {
    if (warning.kind === 'disk') {
      lines.push({ key: 'disk', gameId: null, text: `Server disk is low (${decimal(warning.free_percent)}% free)` });
      continue;
    }
    const game = games.get(warning.game_id) ?? { lags: [] };
    games.set(warning.game_id, game);
    if (warning.kind === 'wal') game.wal = warning.bytes;
    else game.lags.push(`${summaryName(warning.summary)} ${minutesText(warning.minutes)}`);
  }
  for (const [gameId, { wal, lags }] of games) {
    const parts = [...(wal !== undefined ? [`large WAL (${databaseBytes(wal)})`] : []), ...(lags.length ? [`${lags.join(', ')} behind`] : [])];
    lines.push({ key: gameId, gameId, text: `${names.get(gameId) ?? 'Removed game'}: ${parts.join('; ')}` });
  }
  return lines;
}

/** How many lines Databases lists: the top of Server status says only this and links there. */
export const warningCount = (warnings: HealthWarning[]): number => warningLines(warnings, new Map()).length;

/** The day most games were last checked; a row says its own day only when it differs. */
export function checkedDay(games: Database[]): string | null {
  const days = new Map<string, number>();
  for (const game of games) if (game.snapshot) days.set(game.snapshot.date, (days.get(game.snapshot.date) ?? 0) + 1);
  return [...days].sort((a, b) => b[1] - a[1] || b[0].localeCompare(a[0]))[0]?.[0] ?? null;
}

export const gameName = (game: Pick<Database, 'name' | 'platform'>): string =>
  `${game.name} · ${platformLabel(game.platform)}`;
