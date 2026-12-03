// Games home (avn-ux pages.md "Games home"): workspace totals, then a grid of game status cards with
// search, an Active / Archived / All filter and a sort, plus the dashed "Register a game" card.
import { useEffect, useState, type ReactElement } from 'react';
import { Link, useNavigate } from '@tanstack/react-router';
import { Tag } from '@avn/ui';
import { errorMessage } from '@/api';
import { useSession } from '@/app/session';
import { STATE_WORD, ago } from '@/app/IngestMeter';
import { freshest, useLive, type Live } from '@/app/live';
import { lastBrowserPage } from '@/app/browserPage';
import { storeGetSession, storeSetSession } from '@/lib/store';
import { GAME_SECTIONS, PLATFORM_ORDER, gameGroups, gamePath, type GameGroup } from '@/lib/games';
import { WORKSPACE_PAGES } from '@/app/workspacePages';
import type { Game } from '@/lib/types';
import { displayDate, fileSize, number, platformLabel } from '@/lib/format';
import { Empty, Heading, LoadError, Metric, TransientToast } from '@/components/feedback';
import { GameAvatar } from '@/components/GameAvatar';
import { Ico } from '@/components/icons';
import { Pick } from '@/components/Pick';
import { gameName, useDatabaseHealth, warningLines, type WarningLine } from './status/model';

export type HomeFilter = 'active' | 'archived' | 'all';
export type HomeSort = 'recent' | 'name' | 'events' | 'size' | 'newest';
export type HomeListState = { query: string; filter: HomeFilter; sort: HomeSort };

const SORTERS: Record<HomeSort, (a: GameGroup, b: GameGroup) => number> = {
  newest: (a, b) => b.created_at.localeCompare(a.created_at),
  name: (a, b) => a.name.localeCompare(b.name),
  events: (a, b) => b.events - a.events,
  size: (a, b) => b.storage_bytes - a.storage_bytes,
  recent: (a, b) => (b.last_event || '').localeCompare(a.last_event || ''),
};

const SORT_OPTIONS: Array<{ value: HomeSort; label: string }> = [
  { value: 'recent', label: 'Latest activity' },
  { value: 'name', label: 'Name A–Z' },
  { value: 'events', label: 'Most events' },
  { value: 'size', label: 'Largest on disk' },
  { value: 'newest', label: 'Newest first' },
];

/** The groups the list shows for a search, an Active / Archived / All filter and a sort (pure). */
export function homeList(all: GameGroup[], state: HomeListState): GameGroup[] {
  const query = state.query.toLowerCase();
  return all
    .filter((group) => (state.filter === 'all' || (state.filter === 'archived') === group.archived) && `${group.name} ${group.variants.map((item) => item.bundle_id).join(' ')} ${group.notes}`.toLowerCase().includes(query))
    .sort(SORTERS[state.sort]);
}

/** The filter the page opens with: Active, unless every game is archived. */
export const initialHomeFilter = (all: GameGroup[]): HomeFilter => (all.length && all.every((group) => group.archived) ? 'all' : 'active');

/** Where Continue goes, in words: "Levels · Hazelnut Valley" or a workspace page's name. */
export function resumeLabel(href: string, games: Game[]): string {
  const [, first, id, section] = href.split(/[?#]/)[0]!.split('/');
  const game = first === 'games' ? games.find((item) => item.id === id) : undefined;
  if (game) return `${GAME_SECTIONS.find(([key]) => key === section)?.[2] ?? 'Overview'} · ${game.name}`;
  return WORKSPACE_PAGES.find((page) => page.path === `/${first}`)?.label ?? '';
}

/** Continue where you left off is offered once per browser session, not on every visit to Games. */
const RESUME_OFFERED = 'avn-resume-offered';
let resumeOffered = false;
export function takeResumeOffer(): boolean {
  if (resumeOffered || storeGetSession(RESUME_OFFERED)) return false;
  resumeOffered = true;
  storeSetSession(RESUME_OFFERED, '1');
  return true;
}

export function GameCard({ group, canManage, totalsReady = true, totalsFailed = false, live, databaseWarnings = [] }: { group: GameGroup; canManage: boolean; totalsReady?: boolean; totalsFailed?: boolean; live?: Live; databaseWarnings?: WarningLine[] }): ReactElement {
  const missing = canManage ? PLATFORM_ORDER.filter((platform) => !group.variants.some((item) => item.platform === platform)) : [];
  // One word for what is arriving, from the same read as the sidebar chip, so the card never disagrees with it.
  const word = live ? STATE_WORD[live.state] : '';
  const status = group.archived ? <span className="tag bad">Archived</span> : !live ? <span className="tag plain">Loading…</span> : <span className={`tag ${live.state === 'live' ? 'ok dot' : live.state === 'stale' ? 'warn' : 'plain'}`}>{word}</span>;
  const stored = group.variants.reduce((sum, item) => sum + (item.storage_bytes ?? 0), 0);
  return (
    <article className={`game-card ${group.archived ? 'archived' : ''}`}>
      <div className="game-card-header"><GameAvatar name={group.name} games={group.variants} /><span className="game-card-states">
        {databaseWarnings.length ? <Link className="game-database-warning" to="/status" search={{ warning: databaseWarnings.map((line) => line.gameId).join(',') }}
          title={databaseWarnings.map((line) => line.text).join('\n')} aria-label={`Database warning for ${group.name}: ${databaseWarnings.map((line) => line.text).join('. ')}. Open server status.`}><Tag kind="warn">Database warning</Tag></Link> : null}
        {status}
      </span></div>
      <h2><Link className="card-link" to={gamePath(group.primary)}>{group.name}</Link></h2>
      {group.notes ? <p className="game-notes">{group.notes}</p> : null}
      <div className="card-variants">
        {group.variants.map((item) => <Link key={item.id} className={`pill ${item.archived_at ? 'bad' : ''}`} to={gamePath(item)} title={`Open the ${platformLabel(item.platform)} version`}>{platformLabel(item.platform)}{totalsReady && group.variants.length > 1 ? ` · ${number(item.events)}` : ''}</Link>)}
        {missing.map((platform) => <Link key={platform} className="pill variant-add" to="/games/new" search={{ name: group.name, bundle_id: group.primary.bundle_id, platform }}>+ {platformLabel(platform)}</Link>)}
      </div>
      {group.archived ? null : <p className="card-dau" title="Daily active users: distinct player IDs with an event on that local day, editor and development data left out"><strong>{totalsReady ? number(group.dau_today) : '—'}</strong> DAU today <span>{totalsReady ? `· ${number(group.dau_yesterday)} yesterday` : totalsFailed ? '· Unavailable' : '· Loading…'}</span></p>}
      <div className="game-card-footer"><span>{totalsReady ? `${number(group.events)} events` : totalsFailed ? 'Totals unavailable' : 'Loading totals…'} · {fileSize(stored)}</span><span>{group.archived ? 'Collection paused' : live?.age != null ? <span title={group.last_event ? displayDate(group.last_event) : undefined}>Last event {ago(live.age)}</span> : live ? 'Awaiting events' : ''} <Ico name="arrow" size={12} /></span></div>
    </article>
  );
}

const RegisterButton = (): ReactElement => <Link className="button primary" to="/games/new"><Ico name="plus" size={15} /> Register game</Link>;

export function HomePage(): ReactElement {
  const { me, overview, overviewError, retryOverview, workspace, canManageGames, workspaceName } = useSession();
  const health = useDatabaseHealth(me.is_admin, true);
  const warnings = warningLines(health.data?.warnings ?? [], new Map((health.data?.games ?? []).map((game) => [game.id, gameName(game)])));
  const totalsReady = overview.totals_ready !== false;
  const resume = lastBrowserPage(workspace, me.email || me.source, overview.games.map((game) => game.id));
  const navigate = useNavigate();
  // Decided once per mount (a StrictMode re-run keeps the answer) and never logged in the bell.
  const [offer, setOffer] = useState<string | null>(null);
  useEffect(() => { if (resume && offer == null && takeResumeOffer()) setOffer(resume); }, [resume, offer]);
  const live = useLive(overview.games);
  const all = gameGroups(overview.games);
  const archivedCount = all.filter((group) => group.archived).length;
  const [state, setState] = useState<HomeListState>(() => ({ query: '', filter: initialHomeFilter(all), sort: 'recent' }));
  const groups = homeList(all, state);
  const filters: Array<[HomeFilter, string]> = [['active', `Active (${all.length - archivedCount})`], ['archived', `Archived (${archivedCount})`], ['all', `All (${all.length})`]];
  return (
    <>
      <Heading title={me.workspaces.length > 1 || me.is_admin ? `${workspaceName || 'Your'} games` : 'Your games'} actions={canManageGames ? <RegisterButton /> : undefined} />
      {overviewError ? <LoadError error={overviewError} onRetry={retryOverview} /> : null}
      <div className="kpis" aria-label="Workspace totals" aria-busy={!totalsReady && !overviewError}>
        <Metric label="Games" value={number(all.length)} note={`${number(overview.games.length)} platform variant${overview.games.length === 1 ? '' : 's'}`} />
        <Metric label="Events collected" value={totalsReady ? number(overview.events) : '—'} note="Safely stored, never double-counted" />
        <Metric label="Players today" value={totalsReady ? number(overview.dau_today) : '—'} note="Unique player IDs · local time, no editor data" />
        <Metric label="Stored" value={fileSize(overview.storage_bytes ?? 0)} note="What the games' data takes on disk" />
      </div>
      {all.length ? (
        <div className="toolbar games-toolbar">
          <div className="search"><Ico name="search" size={16} /><input id="game-search" type="search" aria-label="Search games" placeholder="Search games…" value={state.query} onChange={(event) => setState({ ...state, query: event.target.value })} /></div>
          <div className="range-modes" role="group" aria-label="Show">{filters.map(([key, label]) => <button key={key} type="button" aria-pressed={state.filter === key} onClick={() => setState({ ...state, filter: key })}>{label}</button>)}</div>
          {/* Without a first answer the warning chips can't show; say so rather than show nothing. A later failure keeps the last answer. */}
          {me.is_admin && health.isError && !health.data ? <span className="muted games-health-unknown" role="status" title={errorMessage(health.error)}>Database health unknown</span> : null}
          <Pick<HomeSort> label="Sort" value={state.sort} options={SORT_OPTIONS} onChange={(sort) => setState({ ...state, sort })} />
        </div>
      ) : null}
      <div id="game-results">
        {!all.length ? (
          <section className="panel">{canManageGames ? <Empty title="Good things begin with a first game" action={<RegisterButton />}>Create a game and we’ll generate its first API key.</Empty> : <Empty title="No games yet">You haven’t been given access to any games. Ask your team lead or the admin.</Empty>}</section>
        ) : groups.length ? (
          <div className="game-grid">
            {groups.map((group) => <GameCard key={group.primary.id} group={group} canManage={canManageGames} totalsReady={totalsReady} totalsFailed={!!overviewError} live={freshest(group.variants.map((item) => live.get(item.id)))} databaseWarnings={me.is_admin ? warnings.filter((line) => group.variants.some((item) => item.id === line.gameId)) : []} />)}
          </div>
        ) : <section className="panel"><Empty title="No games found">Try another search or filter.</Empty></section>}
      </div>
      {offer ? <TransientToast title="Continue where you left off?" detail={resumeLabel(offer, overview.games)} action={{ label: 'Continue', run: () => { void navigate({ href: offer }); } }} onClose={() => setOffer('')} /> : null}
      {!totalsReady || overview.events ? null : (
        <section className="panel section-spacing">
          <div className="panel-header"><div><h2 title="From your first event to your next idea.">A simple start</h2></div><Ico name="pulse" size={17} /></div>
          <ol className="steps">
            <li><span className={`step-number ${all.length ? 'done' : ''}`}>{all.length ? <Ico name="check" size={12} /> : '01'}</span><div><strong>Register your game</strong><p>A name, a platform, and a place for your events. Add the other platform later.</p></div></li>
            <li><span className="step-number">02</span><div><strong>Send your first event</strong><p>Use your game’s API key to start collecting.</p></div></li>
            <li><span className="step-number">03</span><div><strong>Turn data into direction</strong><p>Open the game for levels and players, or export the raw events.</p></div></li>
          </ol>
        </section>
      )}
    </>
  );
}
