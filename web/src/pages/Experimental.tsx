// Experimental features (admin): switch Remote Config (AVNRC) on for chosen games, see how far each
// game's rollout has got, and open its Config page. A switch needs a confirm only when it turns off.
import { useCallback, useState, type ReactElement } from 'react';
import { Link } from '@tanstack/react-router';
import { platformLabel } from '@/lib/format';
import { gameURL, workspaceName } from '@/lib/games';
import { useRead, write } from '@/api';
import { useSession } from '@/app/session';
import { ConfirmDialog, Empty, Heading, QueryRegion, Skeleton, useNotify } from '@/components/feedback';
import { Ico } from '@/components/icons';
import { Checklist, GameRow, useTick } from './experimental/parts';
import { FEATURE, SEARCH_ABOVE, matchGames, offMessage, sortGames, summaryText } from './experimental/model';
import type { ExperimentalGame, ExperimentalList } from './experimental/types';

const PATH = '/v1/experimental';
const gameLabel = (game: ExperimentalGame): string => `${game.name} · ${platformLabel(game.platform)}`;
const LOCKED = 'These switches are locked: the server setting AVN_REMOTE_CONFIG forces it on.';

export function ExperimentalPage(): ReactElement {
  const { me, refresh } = useSession();
  const { toast, toastError } = useNotify();
  const admin = !!me.can_manage_team;
  const query = useRead<ExperimentalList>(admin ? PATH : null, { refetchInterval: 30_000 });
  const now = useTick();
  const [busy, setBusy] = useState<string[]>([]);
  const [turningOff, setTurningOff] = useState<ExperimentalGame | null>(null);
  const [find, setFind] = useState('');

  /** One change. Throws so the confirm dialog can show the server's words; the switch shows them as a toast. */
  const change = useCallback(async (game: ExperimentalGame, next: boolean, undoing = false): Promise<void> => {
    setBusy((ids) => [...ids, game.id]);
    try {
      await write(`${gameURL(game)}/features/${FEATURE}`, { method: 'PUT', body: JSON.stringify({ enabled: next }) });
      // The game's sidebar gains or loses Config, Audiences and Tests with its `features`.
      await Promise.all([refresh(), query.refetch()]);
      toast(`Remote Config turned ${next ? 'on' : 'off'} for ${gameLabel(game)}`, undoing ? null : { label: 'Undo', run: () => void change(game, !next, true).catch(toastError) });
    } finally {
      setBusy((ids) => ids.filter((id) => id !== game.id));
    }
  }, [query, refresh, toast, toastError]);

  if (!admin) return <><Heading title="Experimental features" subtitle="Only the admin can switch these on." /><Link className="button" to="/">Back to games</Link></>;

  const onSwitch = (game: ExperimentalGame, next: boolean) => {
    if (!next) { setTurningOff(game); return; }
    change(game, true).catch(toastError);
  };

  return (
    <>
      <Heading title="Experimental features" />
      <QueryRegion query={query} path={PATH} skeleton={<Skeleton rows={4} columns={3} />}>{(data) => {
        const feature = data.features.find((item) => item.id === FEATURE);
        const games = sortGames(data.games);
        const several = me.workspaces.length > 1;
        const workspaceOf = (game: ExperimentalGame) => (several ? workspaceName(me.workspaces, game.workspace_id) : '');
        const shown = matchGames(games, find, workspaceOf);
        if (!games.length) return <Empty title="No games yet" action={<Link className="button primary" to="/games/new">Register a game</Link>}>Register a game, then switch Remote Config on for it here.</Empty>;
        return (
          <>
            <p className="ax-summary" role="status" title={feature?.about}>{summaryText(feature?.label ?? 'Remote Config (AVNRC)', data)}</p>
            {data.forced_on ? <p className="ax-notice" role="status">{LOCKED}</p> : null}
            <Checklist />
            <section className="panel ax-games">
              <div className="panel-header xp-toolbar">
                <h2>Games</h2>
                {games.length > SEARCH_ABOVE ? <div className="search"><Ico name="search" size={16} /><input type="search" aria-label="Search games" placeholder="Search games…" value={find} onChange={(event) => setFind(event.target.value)} /></div> : null}
              </div>
              {shown.length ? <ul className="ax-list">{shown.map((game) => (
                <GameRow key={game.id} game={game} now={now} locked={data.forced_on} busy={busy.includes(game.id)}
                  workspace={workspaceOf(game)} onSwitch={onSwitch} />
              ))}</ul> : <p className="help panel-body" role="status">No game matches “{find.trim()}”.</p>}
            </section>
          </>
        );
      }}</QueryRegion>
      <ConfirmDialog open={!!turningOff} onClose={() => setTurningOff(null)} danger label="Turn off"
        title={`Turn off Remote Config for ${turningOff ? gameLabel(turningOff) : 'this game'}?`} message={offMessage}
        onConfirm={() => change(turningOff!, false)} />
    </>
  );
}
