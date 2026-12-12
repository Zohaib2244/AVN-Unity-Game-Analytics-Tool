// Plain-language helpers for the Experimental features page: the summary line, the order of the games
// and the sentence that says how far a game's rollout has got.
import { plural, whenText } from '@/lib/format';
import type { ExperimentalGame, ExperimentalList, Rollout } from './types';

export const FEATURE = 'remote_config';

/** "Remote Config is on for 2 of 14 games. A game that’s off gets no config." (or every game when the server forces it). */
export function summaryText(label: string, data: Pick<ExperimentalList, 'forced_on' | 'games'>): string {
  const total = data.games.length;
  const on = data.games.filter((game) => game.features.remote_config).length;
  if (data.forced_on) return `${label} is on for every game on this server (${plural(total, 'game')}).`;
  if (on === 0) return `${label} is off for all ${plural(total, 'game')}, so none gets config.`;
  return `${label} is on for ${on} of ${plural(total, 'game')}. A game that’s off gets no config.`;
}

/** By name, then platform: a steady order, so a game that is switched on or off stays where it is. Does not change the input. */
export function sortGames(games: ExperimentalGame[]): ExperimentalGame[] {
  return [...games].sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base', numeric: true }) || a.platform.localeCompare(b.platform));
}

/** More games than this and the list gets a search box. */
export const SEARCH_ABOVE = 10;

/** The games whose name (or platform, or workspace) holds every word typed. */
export function matchGames(games: ExperimentalGame[], query: string, workspace: (game: ExperimentalGame) => string = () => ''): ExperimentalGame[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return games;
  return games.filter((game) => { const text = `${game.name} ${game.platform} ${workspace(game)}`.toLowerCase(); return words.every((word) => text.includes(word)); });
}

const AI_WORDS: Record<NonNullable<Rollout['ai_mode']>, string> = { propose: 'on', advise: 'advice only', off: 'off' };

/** One short phrase of a rollout line; `tone` marks the ones that need a look (warn) or are wrong (bad). */
export type RolloutPart = { text: string; tone?: 'warn' | 'bad' };

const isError = (rollout: ExperimentalGame['rollout']): rollout is { error: string } => !!rollout && 'error' in rollout;

/** How far an enabled game's rollout has got, as short phrases the page joins with a dot. */
export function rolloutLine(rollout: ExperimentalGame['rollout'], now = Date.now()): RolloutPart[] {
  if (!rollout) return [];
  if (isError(rollout)) return [{ text: 'Couldn’t read this game’s config. Open Config to look.', tone: 'bad' }];
  const parts: RolloutPart[] = [];
  if (rollout.kill) parts.push({ text: 'Kill switch is ON: every player gets defaults', tone: 'bad' });
  if (rollout.published_version == null) {
    parts.push({ text: 'Nothing published yet: add variables on the Config page', tone: 'warn' });
  } else {
    parts.push({ text: `Version ${rollout.published_version} published ${whenText(rollout.published_at, now)}` });
    parts.push({ text: plural(rollout.variables, 'variable') });
  }
  if (rollout.builds === 0) {
    parts.push({ text: 'No build has asked for config yet: the SDK changes are needed', tone: 'warn' });
  } else {
    parts.push({ text: `${plural(rollout.builds, 'build')} ${rollout.builds === 1 ? 'has' : 'have'} asked for config, the latest ${whenText(rollout.last_build_seen, now)}` });
  }
  if (rollout.running_tests > 0) parts.push({ text: `${plural(rollout.running_tests, 'test')} running` });
  // Only a server with the test planner says how it is set.
  if (rollout.ai_mode) parts.push({ text: `AI proposals: ${AI_WORDS[rollout.ai_mode] ?? 'off'}` });
  return parts;
}

/** The four steps of a rollout, in order. Plain text on the page. */
export const CHECKLIST = [
  'Turn Remote Config on for one game.',
  'Ship a build of that game with the Remote Config SDK.',
  'Publish a first config on the game’s Config page.',
  'Check its Delivery numbers on Config, then turn on the next game.',
] as const;

export const offMessage = 'Games go back to their built-in values. Drafts and versions are kept, and come back if you turn it on again.';
