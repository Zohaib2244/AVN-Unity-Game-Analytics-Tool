// Players: a sortable list with added event-based columns and "Players who…" groups. The added columns are
// remembered per game (`avn-players-view-<id>`) and shown as chips beside the Columns menu, where "Add column"
// builds one in a popover. `?player=` shows one player as a page in place of the list (Back returns to it).
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactElement } from 'react';
import { useNavigate, useSearch } from '@tanstack/react-router';
import { freshness, markFresh, refreshAll, useRead } from '@/api';
import { Empty, Heading, QueryRegion, Skeleton, useNotify } from '@/components/feedback';
import { FilterBar, useFilters } from '@/components/Filters';
import { Ico } from '@/components/icons';
import { filterQuery } from '@/lib/filters';
import { number, relativeTime } from '@/lib/format';
import { gamePath, gameURL } from '@/lib/games';
import { storeGet, storeSet, useStorePushed } from '@/lib/store';
import type { Catalog, EventRule, Game, PlayerRow, PlayersResult } from '@/lib/types';
import { PlayerPage, type PlayerBrowse } from './player/PlayerView';
import { GroupBar, GroupsMenu, libraryPath, type SavedChipGroup } from './players/Groups';
import { chipsFromSearch, eventLinkScope, groupParam, knownChips, legacyChips, type Chip, type GroupCounts } from './players/chips';
import { ColumnsMenu } from './players/ColumnsMenu';
import { addedColumn, columnLayout, insertColumn, removeColumn, type ColumnLayout } from './players/columnLayout';
import { CustomColumns } from './players/CustomColumns';
import { PlayersTable } from './players/PlayersTable';
import { MAX_METRICS, PAGE_SIZE, metricLabel, rulesBody, validSort } from './players/rules';

// `fold` is no longer used (it folded the old Extra columns drawer); saved views may still carry it.
type PlayersView = ColumnLayout & { sort: string; order: 'asc' | 'desc'; conditions: EventRule[]; fold?: Record<string, boolean> };
const EMPTY_CATALOG: Catalog = { events: [] };
const viewKey = (game: Pick<Game, 'id'>) => `avn-players-view-${game.id}`;
function loadView(game: Pick<Game, 'id'>): PlayersView {
  const saved = storeGet<Partial<Omit<PlayersView, 'metrics'> & { metrics: Array<EventRule & { _columnId?: string }> }>>(viewKey(game));
  const legacyColumns: string[] = [];
  const metrics = (saved?.metrics ?? []).filter((metric) => metric.event).map((metric) => {
    if (metric._columnId) return { ...metric, _columnId: metric._columnId };
    const added = addedColumn(metric);
    legacyColumns.push(added._columnId);
    return added;
  });
  return {
    sort: 'last_seen', order: 'desc', conditions: [], ...saved,
    metrics,
    columns: saved?.columns ? [...saved.columns, ...legacyColumns] : undefined,
  };
}

function FreshStamp(): ReactElement {
  const updated = useSyncExternalStore(freshness.subscribe, freshness.get);
  return <button type="button" className="fresh" onClick={() => void refreshAll()} title="Refresh this page" aria-label="Refresh this page"><Ico name="refresh" size={13} /><span>Updated {relativeTime(updated)}</span></button>;
}

export function PlayersPage({ game }: { game: Game }): ReactElement {
  const { toast } = useNotify();
  const navigate = useNavigate();
  const query = useSearch({ strict: false }) as Record<string, string | undefined>;
  const player = query.player || null;
  const { chip, event_from: eventFrom, event_to: eventTo } = query;
  const linkedScope = useMemo(() => eventLinkScope(chip, eventFrom, eventTo), [chip, eventFrom, eventTo]);
  const [filters, setFilters] = useFilters(game, false, linkedScope);
  const [view, setViewState] = useState<PlayersView>(() => loadView(game));
  const latestView = useRef(view);
  latestView.current = view;
  const setView = useCallback((update: (view: PlayersView) => PlayersView) => setViewState((previous) => { const next = update(previous); storeSet(viewKey(game), next); return next; }), [game]);
  useStorePushed(viewKey(game), () => { setViewState(loadView(game)); setOffset(0); });
  const [typed, setTyped] = useState('');
  const [search, setSearch] = useState('');
  const [offset, setOffset] = useState(0);
  const [browse, setBrowse] = useState<PlayerBrowse | undefined>();
  useEffect(() => { const timer = setTimeout(() => setSearch(typed.trim()), 250); return () => clearTimeout(timer); }, [typed]);

  // The group being shown: a saved group (id) or unsaved chips; "See these players" links arrive as chips.
  const groupKey = `avn-players-group-${game.id}`;
  const [group, setGroupState] = useState<{ id: string | null; chips: Chip[] }>(() => {
    const linked = chipsFromSearch(query);
    if (linked.length) return { id: null, chips: linked };
    const stored = storeGet<{ id: string | null; chips: Chip[] }>(groupKey);
    const saved = stored ? { ...stored, chips: knownChips(stored.chips ?? []) } : { id: null, chips: [] };
    const old = loadView(game).conditions.filter((rule) => rule.event);
    if (!old.length) return saved;
    return { id: null, chips: [...saved.chips, ...legacyChips(old)] };
  });
  const setGroup = (next: { id: string | null; chips: Chip[] }) => { setGroupState(next); storeSet(groupKey, next); };
  useEffect(() => { if (view.conditions.length && !chipsFromSearch(query).length) { storeSet(groupKey, group); setView((v) => ({ ...v, conditions: [] })); } }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const counts = useRead<GroupCounts>(`${gameURL(game)}/insights/player-group-counts?${filterQuery(filters)}`);
  const library = useRead<SavedChipGroup[]>(`${libraryPath(game)}?kind=players`);
  // A saved group may hold a chip of a kind since removed; the server reads it without that chip, so it is shown without it.
  const libraryItems = useMemo(() => library.data?.map((item) => ({ ...item, definition: { ...item.definition, chips: knownChips(item.definition.chips ?? []) } })), [library.data]);
  const savedGroup = group.id ? libraryItems?.find((item) => item.id === group.id) ?? null : null;
  const playerGroup = groupParam(group.chips);
  const catalogQuery = useRead<Catalog>(`${gameURL(game)}/insights/catalog?${filterQuery(filters)}`);
  const catalog = catalogQuery.data ?? EMPTY_CATALOG;
  const body = useMemo(() => rulesBody({ ...view, conditions: [] }), [view]);
  const rulesJSON = body.conditions.length || body.metrics.length ? JSON.stringify(body) : '';
  const sort = validSort(view.sort, body.metrics);
  useEffect(() => { setOffset(0); }, [filters, search, sort, view.order, rulesJSON, playerGroup]);
  const playersPath = `${gameURL(game)}/insights/players?${filterQuery(filters)}&${new URLSearchParams([['search', search], ['offset', String(offset)], ['sort', sort], ['order', view.order], ...(rulesJSON ? [['rules', rulesJSON]] : []), ...(playerGroup ? [['player_group', playerGroup]] : [])])}`;
  const players = useRead<PlayersResult>(playersPath);
  useEffect(() => { if (players.data) markFresh(); }, [players.data]);
  const total = players.data?.total ?? null;

  const reload = () => setOffset(0);
  const setSort = (key: string) => setView((v) => (v.sort === key ? { ...v, order: v.order === 'desc' ? 'asc' : 'desc' } : { ...v, sort: key, order: 'desc' }));
  const layout = columnLayout(view);
  const saveMetric = (rule: EventRule, key?: string) => {
    if (key) setView((v) => ({ ...v, metrics: v.metrics.map((metric) => metric._columnId === key ? { ...rule, _columnId: key } : metric) }));
    else {
      const metric = addedColumn(rule);
      setView((v) => insertColumn(v, metric));
    }
    reload();
  };
  const removeMetric = (key: string) => {
    const at = view.metrics.findIndex((metric) => metric._columnId === key);
    const metric = view.metrics[at];
    if (!metric) return;
    const place = { index: layout.order.indexOf(key), shown: layout.shown.includes(key) };
    setView((v) => removeColumn(v, key));
    reload();
    const restore = () => {
      if (latestView.current.metrics.length >= MAX_METRICS) {
        toast(`Remove another column to restore “${metricLabel(metric)}”.`, { label: 'Undo', run: restore });
        return;
      }
      setView((v) => insertColumn(v, metric, at, place));
      reload();
    };
    toast(`Column “${metricLabel(metric)}” removed.`, { label: 'Undo', run: restore });
  };

  // Previous / Next on a player walk this page of players; Back returns to the list as it was.
  const open = useCallback((id: string, index: number, rows: PlayerRow[]) => {
    setBrowse({ index, total: rows.length, load: async (position: number) => (rows[position] ? { id: rows[position].player } : undefined) });
    void navigate({ to: gamePath(game, 'players'), search: { ...query, player: id }, resetScroll: false });
  }, [game, navigate, query]);
  const close = () => { setBrowse(undefined); const { player: _player, ...rest } = query; void navigate({ to: gamePath(game, 'players'), search: rest, resetScroll: false }); };

  const tableKeys = new Map(view.metrics.map((metric, index) => [metric._columnId, `metric${index}`]));
  const tableOrder = layout.order.filter((key) => layout.shown.includes(key)).map((key) => tableKeys.get(key) ?? key);
  if (player) return <PlayerPage game={game} player={player} filters={filters} browse={browse} onBack={close} />;
  return (
    <>
      <Heading title="Players" subtitle="Open a player to read their events." />
      <FilterBar game={game} state={filters} onChange={setFilters} context={players.data?.context || {}} />
      <div className="players-layout">
        <div className="players-main">
          <GroupBar key={group.id ?? 'new'} lead={<GroupsMenu counts={counts.data} countsError={counts.isError} items={libraryItems} selected={group.id} unsaved={group.id ? [] : group.chips} total={total} onSelect={(item) => setGroup(item ? { id: item.id, chips: item.definition.chips } : { id: null, chips: [] })} />} game={game} chips={group.chips} onChips={(chips) => setGroup({ ...group, chips })} saved={savedGroup} catalog={catalog} total={total}
            onSaved={(item) => setGroup({ id: item.id, chips: item.definition.chips })} onDeleted={() => setGroup({ id: null, chips: [] })} />
      <section className="panel players-panel">
        {/* Search and table actions share one row. On narrow screens the added columns sit just below. */}
        <div className="panel-header players-head">
          <h2 className="sr-only">Players</h2>
          <div className="search"><Ico name="search" size={16} /><input type="search" aria-label="Search players" placeholder="Player ID" value={typed} onChange={(e) => setTyped(e.target.value)} /></div>
          <FreshStamp />
          <CustomColumns metrics={view.metrics} catalog={catalog} onSave={saveMetric} onRemove={removeMetric} />
          <ColumnsMenu layout={layout} onChange={(columns, columnOrder) => setView((v) => ({ ...v, columns, columnOrder }))} />
        </div>
        <QueryRegion query={players} path={`${gameURL(game)}/insights/players`} skeleton={<Skeleton kind="table" rows={8} columns={7} />}>
          {(data) => (data.players.length ? (
            <>
              <PlayersTable game={game} rows={data.players} metrics={body.metrics} visibleColumns={tableOrder} sort={sort} order={view.order} timezone={filters.timezone} onSort={(key) => { setSort(key); reload(); }} onOpen={(id, index) => open(id, index, data.players)} />
              <div className="pager">
                <span className="small muted">{number(offset + 1)}–{number(offset + data.players.length)} of {number(data.total)}</span>
                <span><button type="button" className="button" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>Previous</button> <button type="button" className="button" disabled={offset + data.players.length >= data.total} onClick={() => setOffset(offset + PAGE_SIZE)}>Next</button></span>
              </div>
            </>
          ) : (
            <Empty title={search || playerGroup ? 'No matching players' : 'No players'}>{search || playerGroup ? 'Try another ID, or loosen a condition of the group.' : 'Try a different date range or clear your filters.'}</Empty>
          ))}
        </QueryRegion>
      </section>
        </div>
      </div>


    </>
  );
}
