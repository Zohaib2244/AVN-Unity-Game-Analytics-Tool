// Levels: progress (with a level page for ?level=N), release comparisons and player groups.
// Filters, sorting, the players shown and chosen releases are remembered
// per game in this browser; the open view and level are in the address, so a link can copy them.
import { useCallback, useEffect, useMemo, useState, type ReactElement } from 'react';
import { useNavigate, useSearch } from '@tanstack/react-router';
import { useRead } from '@/api';
import { resolveRange } from '@/components/DateRange';
import { FilterBar, useFilters } from '@/components/Filters';
import { Heading } from '@/components/feedback';
import { gamePath } from '@/lib/games';
import { storeGet, storeSet, useStorePushed } from '@/lib/store';
import type { Game, LevelsResult } from '@/lib/types';
import { PlayerViewer, type PlayerBrowse } from './player/PlayerView';
import { LevelCompare } from './levels/LevelCompare';
import { LevelFeatures } from './levels/LevelFeatures';
import { LevelPage } from './levels/LevelPage';
import { LevelTable } from './levels/LevelTable';
import { LevelScopeControls } from './levels/LevelScopeControls';
import { PlayerGroups } from './levels/PlayerGroups';
import { forgetSpot } from './levels/levelReturn';
import { cleanNavigation, fetchSizeOf, navigationKey, type LevelNavigation, type ReleasePrefs, type SavedLevelView } from './levels/levelMath';
import { isCompareView, levelDetailPath, levelRowsPath, levelsPath, releasesKey, type DrillState } from './levels/levelPaths';

export function LevelsPage({ game }: { game: Game }): ReactElement {
  const navigate = useNavigate();
  const search = useSearch({ strict: false }) as Record<string, string | undefined>;
  const [filters, updateFilters] = useFilters(game, true);
  const [nav, setNavState] = useState<LevelNavigation>(() => cleanNavigation(storeGet<Partial<LevelNavigation>>(navigationKey(game))));
  const setNav = (patch: Partial<LevelNavigation>) => setNavState((previous) => { const next = { ...previous, ...patch }; storeSet(navigationKey(game), next); return next; });
  useStorePushed(navigationKey(game), () => setNavState(cleanNavigation(storeGet<Partial<LevelNavigation>>(navigationKey(game)))));
  const [prefs, setPrefsState] = useState<ReleasePrefs>(() => storeGet<ReleasePrefs>(releasesKey(game)) ?? {});
  const setPrefs = (next: ReleasePrefs) => { setPrefsState(next); storeSet(releasesKey(game), next); };
  const [jump, setJump] = useState<{ level: number } | null>(null);
  const [browse, setBrowse] = useState<PlayerBrowse | undefined>();
  useEffect(() => () => forgetSpot(game.id), [game.id]);

  // ?level=12 opens that level's page; ?view=compare opens Compare releases (the view is also remembered).
  const pageLevel = search.level != null && Number.isInteger(Number(search.level)) ? Number(search.level) : null;
  // Levels always opens on Level Flow; the other views open from the buttons or from ?view=.
  const chosen = search.view;
  const view: 'table' | 'compare' | 'groups' | 'features' = pageLevel != null ? 'table' : chosen === 'groups' ? 'groups' : chosen === 'features' ? 'features' : chosen && isCompareView(chosen) ? 'compare' : 'table';

  const base = levelsPath(game, filters, nav.scope, nav.excludeReturners);
  const path = pageLevel == null ? levelRowsPath(base, nav.sort, fetchSizeOf(nav.pageSize)) : levelDetailPath(base, pageLevel);
  const levels = useRead<LevelsResult>(path, { enabled: view === 'table', keepPrevious: false });
  // The players each level's drill has been opened on (group, sort) last; kept while the dates and filters stay.
  const memory = useMemo(() => new Map<number, DrillState>(), [base]);

  const listPath = gamePath(game, 'levels');
  const chooseView = (next: 'table' | 'compare' | 'groups' | 'features') => {
    if (next === view && pageLevel == null) return;
    void navigate({ to: listPath, search: { view: next }, replace: true });
  };
  const openLevel = (level: number) => { void navigate({ to: listPath, search: { level: String(level) } }); };
  // A player opens in the centred viewer over the level they were found on (?level=12&player=…);
  // Previous / Next walk the players listed. Closing leaves the level page as it was.
  const player = search.player || null;
  const openPlayer = useCallback((id: string, index: number, ids: string[]) => {
    setBrowse({ index, total: ids.length, load: async (position: number) => (ids[position] ? { id: ids[position] } : undefined) });
    void navigate({ to: listPath, search: (previous: Record<string, string | undefined>) => ({ ...previous, player: id }), resetScroll: false });
  }, [listPath, navigate]);
  const closePlayer = () => { setBrowse(undefined); void navigate({ to: listPath, search: (previous: Record<string, string | undefined>) => { const { player: _player, ...rest } = previous; return rest; }, replace: true, resetScroll: false }); };
  const jumpFromCompare = (level: number) => { setJump({ level }); chooseView('table'); };
  const restore = (saved: SavedLevelView) => {
    updateFilters(() => ({ ...saved.filters, range: resolveRange(saved.filters.range?.preset || '30', saved.filters.range) }));
    setNav(cleanNavigation(saved));
    setPrefs(saved.tools || {});
  };

  return (
    <>
      <Heading title="Levels" subtitle="Where players stop, level by level." />
      {view !== 'groups' ? <FilterBar playerGroups game={game} state={filters} onChange={updateFilters} context={levels.data ? { anonymous_events: levels.data.context.anonymous_events } : {}} /> : null}
      <div className="levels-bar">
        <div className="range-modes route-tabs levels-views" role="group" aria-label="Levels view">
          <button type="button" aria-pressed={view === 'table'} onClick={() => chooseView('table')}>Level flow</button>
          <button type="button" aria-pressed={view === 'features'} onClick={() => chooseView('features')}>Occurrence &amp; drop</button>
          <button type="button" aria-pressed={view === 'compare'} onClick={() => chooseView('compare')}>Compare releases</button>
          <button type="button" aria-pressed={view === 'groups'} onClick={() => chooseView('groups')}>Compare player groups</button>
        </div>
        {/* Which players the numbers count sits in one place for every view that uses it. */}
        {view !== 'groups' ? <LevelScopeControls nav={nav} onChange={setNav} /> : null}
      </div>
      {view === 'groups' ? (
        <PlayerGroups game={game} filters={filters} onFilters={updateFilters} onOpenPlayer={openPlayer} />
      ) : view === 'features' ? (
        <LevelFeatures game={game} filters={filters} scope={nav.scope} excludeReturners={nav.excludeReturners} onOpen={(level) => { setJump({ level }); chooseView('table'); }} />
      ) : view === 'compare' ? (
        <LevelCompare game={game} filters={filters} nav={nav} prefs={prefs} onPrefs={setPrefs} onRestore={restore} onJump={jumpFromCompare} />
      ) : pageLevel != null ? (
        <LevelPage game={game} filters={filters} scope={nav.scope} excludeReturners={nav.excludeReturners} level={pageLevel} query={levels} path={path} memory={memory} onOpenPlayer={openPlayer} />
      ) : (
        <LevelTable key={path} game={game} filters={filters} scope={nav.scope} nav={nav} onNav={setNav} query={levels} path={path} base={base} jump={jump} onJumped={() => setJump(null)} onOpen={openLevel} />
      )}
      <PlayerViewer game={game} player={player} filters={filters} browse={browse} onClose={closePlayer} />
    </>
  );
}
