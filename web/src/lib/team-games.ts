// How a member's game access reads on the Team page.
import { number } from './format';
import type { TeamPerson } from './types';

export type GameAccess = 'all' | 'list';

export const accessOf = (person: Pick<TeamPerson, 'all_games'>, workspace: string | null): GameAccess =>
  workspace && person.all_games.includes(workspace) ? 'all' : 'list';

/** "All games", or "N games" (or "None yet") for a hand-picked list; `known` are the ids still in the workspace. */
export function gamesLabel(person: Pick<TeamPerson, 'all_games' | 'game_ids'>, workspace: string | null, known: Set<string>): string {
  if (accessOf(person, workspace) === 'all') return 'All games';
  const count = person.game_ids.filter((id) => known.has(id)).length;
  return count ? `${number(count)} game${count === 1 ? '' : 's'}` : 'None yet';
}
