// "Level flow": one toolbar (jump to a level, the flags, sort, Display, Chart), a plain-words answer naming the
// levels worth a look, the table of every level (a step of rows at a time, “Load more” adds the next). Chart opens players remaining by level.
// A row or a level opens that level's page. Drops and quits are drawn against per-game flag thresholds.
import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type MouseEvent, type ReactElement } from 'react';
import { useQueries, type UseQueryResult } from '@tanstack/react-query';
import { defaultRangeExtractor, useVirtualizer, useWindowVirtualizer, type Range } from '@tanstack/react-virtual';
import { Link } from '@tanstack/react-router';
import { freshnessMs, prefetch, readFn, readKey, useRead } from '@/api';
import { AnimatePresence, motion } from 'motion/react';
import { Empty, QueryRegion, Skeleton, useNotify } from '@/components/feedback';
import { Ico, type IcoName } from '@/components/icons';
import type { ActiveFilters } from '@/lib/filters';
import { duration, number, plural } from '@/lib/format';
import { useStored } from '@/lib/store';
import { POP } from '@/lib/motion';
import { gamePath } from '@/lib/games';
import type { Game, LevelChart, LevelDifficulty, LevelRow, LevelsResult } from '@/lib/types';
import { clampPage, fetchSizeOf, levelDrillGroup, levelPageOffsets, loadMoreLabel, pageSizeOf, shownRows, type LevelNavigation, type LevelPageSize, type LevelScope, type LevelSort } from './levelMath';
import { difficultyPath, drillPagePath, levelPositionPath, levelRangesPath, levelRowsPath } from './levelPaths';
import { FewValue, HeatValue } from './LevelHeat';
import { LevelDisplayMenu } from './LevelDisplayMenu';
import { LevelAnswer, LevelSummary } from './LevelSummary';
import { cleanDisplay, displayKey, heatOf, type LevelDisplay } from './levelDisplay';
import { forgetSpot, rememberSpot, returnSpot, scrollBackTo } from './levelReturn';

const SORTS: Array<[LevelSort, string]> = [['level', 'Level order'], ['drop', 'Highest total drop'], ['failquit', 'Most failers who quit'], ['completion', 'Lowest completion'], ['tries', 'Most tries per player'], ['time', 'Slowest']];
const PAGE_SIZES: Array<[LevelPageSize, string]> = [['25', '25 levels'], ['50', '50 levels'], ['100', '100 levels'], ['200', '200 levels'], ['all', 'All levels']];

/** The drop to the next level as a link to the level: a heat cell or bar against the drop flag. */
function DropCell({ game, row, display, excludeReturners }: { game: Game; row: LevelRow; display: LevelDisplay; excludeReturners: boolean }): ReactElement {
  const transition = row.transition;
  if (!transition?.available) return <span className="muted" title="No starters here or no observed start for the next numbered level. The next level may not exist or may be unlogged.">—</span>;
  const net = transition.net_change ?? 0;
  const netText = net > 0 ? `net gain +${number(net)}` : net < 0 ? `net loss ${number(Math.abs(net))}` : 'no net change';
  return (
    <Link to={gamePath(game, 'levels')} search={{ level: String(row.level) }} className="level-drop-button" title={`${excludeReturners ? 'No return observed · ' : ''}${number(transition.total_drop)} players started this level but have no later start of level ${transition.next_level} by the end of these dates · ${netText} (filtered starter totals, includes players entering midway)`}>
      {row.low_sample
        ? <FewValue part={transition.total_drop} whole={row.started} title={`${number(transition.total_drop)} of ${number(row.started)} did not start level ${transition.next_level}`} />
        : <HeatValue value={transition.drop_percent ?? 0} threshold={display.dropFlag} style={display.style} counts={display.counts} count={number(transition.total_drop)} title={`${number(transition.total_drop)} of ${number(row.started)} did not start level ${transition.next_level}`} />}
    </Link>
  );
}

/** Of the players who failed this level, how many then left for good: failing and playing on is fine, failing and leaving is the problem. */
function FailQuitCell({ game, row, display, excludeReturners }: { game: Game; row: LevelRow; display: LevelDisplay; excludeReturners: boolean }): ReactElement {
  const transition = row.transition;
  if (!transition?.available) return <span className="muted" title="Needs a later level to tell who left.">—</span>;
  if (!transition.failed) return <span className="muted" title="Nobody failed this level in these days.">—</span>;
  return (
    <Link to={gamePath(game, 'levels')} search={{ level: String(row.level), group: 'failed_left' }} className="level-drop-button" title={`${number(transition.failed_left)} of ${number(transition.failed)} players who failed level ${row.level} did not pass it or play on. ${excludeReturners ? 'All counts use the selected player group.' : `${number(transition.failed_kept_playing)} failed and kept playing.`}`}>
      {row.low_sample
        ? <FewValue part={transition.failed_left ?? 0} whole={transition.failed} title={`${number(transition.failed_left)} of ${number(transition.failed)} who failed then left`} />
        : <HeatValue value={transition.fail_drop_percent ?? 0} threshold={display.quitFlag} style={display.style} counts={display.counts} count={`${number(transition.failed_left)}/${number(transition.failed)}`} title={`${number(transition.failed_left)} of ${number(transition.failed)} who failed then left`} />}
    </Link>
  );
}

const Th = ({ icon, children, title }: { icon: IcoName; children: string; title?: string }): ReactElement => <th className="num" title={title}><Ico name={icon} size={13} className="th-ico" />{children}</th>;

type Props = {
  game: Game;
  filters: ActiveFilters;
  scope: LevelScope;
  nav: LevelNavigation;
  onNav: (patch: Partial<LevelNavigation>) => void;
  query: UseQueryResult<LevelsResult>;
  path: string;
  base: string;
  /** A jump requested from elsewhere (Compare releases): the table scrolls to and highlights that level. */
  jump: { level: number } | null;
  onJumped: () => void;
  onOpen: (level: number) => void;
};

const ROW_HEIGHT = 34;

export function LevelTable({ game, filters, scope, nav, onNav, query, path, base, jump, onJumped, onOpen }: Props): ReactElement {
  // Levels far harder than their neighbours: one more chip in the answer strip; nothing shown while it loads or fails.
  // The finder counts every player, so it is only asked (and shown) when the table does too.
  const everyone = scope !== 'first_session' && !nav.excludeReturners;
  const difficulty = useRead<LevelDifficulty>(difficultyPath(game, filters), { enabled: everyone });
  const { toast } = useNotify();
  // `page` is how many extra steps of rows are loaded (0 = the first step). Back from a level's page: the same rows
  // loaded, then the same scroll position once they are there.
  const [spot] = useState(() => returnSpot(game.id));
  const [page, setPage] = useState(spot?.page ?? 0);
  const [nextPage, setNextPage] = useState<number | null>(null);
  const returning = useRef(spot);
  const [highlight, setHighlight] = useState<{ level: number; index: number; pending: boolean } | null>(null);
  const [lookingFor, setLookingFor] = useState<number | null>(null);
  const [jumpText, setJumpText] = useState('');
  const box = useRef<HTMLDivElement>(null);
  const body = useRef<HTMLTableSectionElement>(null);
  const [rail, setRail] = useState(false);
  const [margin, setMargin] = useState(0);
  const data = query.data;
  const total = data?.total ?? 0;
  const size = fetchSizeOf(nav.pageSize);
  const current = clampPage(page, nav.pageSize, total);
  const minimum = data?.context.minimum_players ?? 0;
  const [stored, setDisplay] = useStored<unknown>(displayKey(game), null);
  const display = useMemo(() => cleanDisplay(stored), [stored]);
  const [summary, setSummary] = useState(false);
  const chartPath = levelRangesPath(base);
  const chart = useRead<LevelChart>(chartPath, { enabled: summary });
  const position = useRead<{ index: number | null }>(lookingFor == null ? null : levelPositionPath(base, lookingFor, nav.sort), { keepPrevious: false });
  const flagged = data?.drops?.reduce((count, [drop, levels]) => count + (heatOf(drop, display.dropFlag).over ? levels : 0), 0) ?? 0;
  const shown = shownRows(current, nav.pageSize, total);
  const more = loadMoreLabel(current, nav.pageSize, total);

  useLayoutEffect(() => {
    if (!body.current || !box.current) return;
    const narrow = getComputedStyle(box.current).overflowY === 'auto';
    if (narrow !== rail) setRail(narrow);
    const top = body.current.getBoundingClientRect().top;
    const position = narrow ? top - box.current.getBoundingClientRect().top + box.current.scrollTop : top + window.scrollY;
    if (Math.abs(position - margin) > 1) setMargin(position);
  });
  const pendingIndex = highlight?.pending ? highlight.index : null;
  const rangeExtractor = useCallback((range: Range) => {
    const indices = defaultRangeExtractor(range);
    if (pendingIndex == null || indices.includes(pendingIndex)) return indices;
    return [...indices, pendingIndex].sort((a, b) => a - b);
  }, [pendingIndex]);
  const virtualOptions = { count: shown, rangeExtractor, estimateSize: () => ROW_HEIGHT, overscan: 8, scrollMargin: margin };
  const pageRows = useWindowVirtualizer({ ...virtualOptions, enabled: !rail });
  const railRows = useVirtualizer({ ...virtualOptions, enabled: rail, getScrollElement: () => box.current });
  const virtual = rail ? railRows : pageRows;
  const items = virtual.getVirtualItems();
  const step = pageSizeOf(nav.pageSize, total);
  const requestedOffset = (nextPage ?? current) * step;
  const offsets = levelPageOffsets(items.map((item) => item.index), requestedOffset, size);
  const pages = useQueries({
    queries: offsets.map((offset) => {
      const url = levelRowsPath(base, nav.sort, size, offset);
      return { queryKey: readKey(url), queryFn: readFn<LevelsResult>(url), staleTime: freshnessMs(url) };
    }),
  });
  const pageByOffset = new Map(offsets.map((offset, index) => [offset, pages[index]!]));
  const nextLoaded = nextPage != null && pageByOffset.get(requestedOffset)?.isSuccess;
  useLayoutEffect(() => {
    if (!nextLoaded) return;
    setPage(nextPage);
    setNextPage(null);
  }, [nextLoaded, nextPage]);
  const rowAt = (index: number) => {
    const offset = Math.floor(index / size) * size;
    return (offset ? pageByOffset.get(offset)?.data : data)?.levels[index - offset];
  };

  const showLevel = (level: number, index: number) => {
    setNextPage(null);
    setPage(Math.max(current, Math.floor(index / step)));
    setHighlight({ level, index, pending: true });
  };
  const jumpTo = (level: number) => {
    const index = data?.levels.findIndex((row) => row.level === level) ?? -1;
    if (index >= 0) {
      setLookingFor(null);
      showLevel(level, index);
    } else {
      setLookingFor(level);
    }
  };
  useEffect(() => { if (jump && data) { jumpTo(jump.level); onJumped(); } }, [jump, data]);
  useEffect(() => {
    if (lookingFor == null) return;
    if (position.data) {
      const { index } = position.data;
      if (index == null) toast('No data for that level in the current filters.');
      else showLevel(lookingFor, index);
      setLookingFor(null);
    } else if (position.isError) {
      toast('Couldn’t find the level. Try again.');
      setLookingFor(null);
    }
  }, [lookingFor, position.data, position.isError]);
  const ready = highlight?.pending && rowAt(highlight.index)?.level === highlight.level;
  useEffect(() => {
    if (!ready) return;
    const link = box.current?.querySelector<HTMLElement>(`[data-level-row="${highlight.level}"] .level-open`);
    if (!link) return;
    link.scrollIntoView({ block: 'center', behavior: 'instant' });
    link.focus({ preventScroll: true });
    setHighlight({ ...highlight, pending: false });
  }, [highlight, ready, items]);

  useLayoutEffect(() => {
    if (!returning.current || !data?.levels.length) return;
    const { y, tableY } = returning.current;
    returning.current = null; forgetSpot(game.id);
    if (box.current) box.current.scrollTop = tableY ?? 0;
    return scrollBackTo(y);
  }, [data, game.id]);

  const onJumpSubmit = (event: FormEvent<HTMLFormElement>) => { event.preventDefault(); jumpTo(Number(jumpText)); };
  const openRow = (event: MouseEvent<HTMLTableRowElement>, level: number) => {
    if ((event.target as Element).closest('a, button')) return;
    onOpen(level);
  };

  const columns = display.columns;
  const span = 1 + Object.values(columns).filter(Boolean).length;
  const failed = pages.find((result) => result.isError);
  const loading = pages.some((result) => result.isPending);
  const after = virtual.getTotalSize() - (items.length ? items[items.length - 1]!.end - margin : 0);
  const spacer = (height: number) => height > 0 ? <tr aria-hidden="true"><td colSpan={span} className="level-space" style={{ height }} /></tr> : null;
  return (
    <section className="panel levels-panel" onClickCapture={() => rememberSpot(game.id, { y: window.scrollY, page: current, tableY: box.current?.scrollTop })}>
      <div className="levels-navigation">
        <form id="levels-jump-form" onSubmit={onJumpSubmit} aria-busy={lookingFor != null}>
          <label htmlFor="levels-jump" className="icon-field"><Ico name="search" size={14} /><span className="sr-only">Jump to level</span></label>
          <input id="levels-jump" type="text" inputMode="numeric" pattern="[0-9]*" required placeholder="Jump to level" title="Type a level number and press Enter" value={jumpText} onChange={(event) => setJumpText(event.target.value)} />
        </form>
        <span className="level-flags" title="Cells over these percentages are tinted: hotter the further over. Change them in Display.">
          <Ico name="flag" size={13} /> Flagging drops &gt; {display.dropFlag}%{columns.failquit ? ` · quits > ${display.quitFlag}%` : ''}
          <AnimatePresence initial={false} mode="popLayout">{flagged ? <motion.b key="n" className="level-flagged" {...POP}>{flagged} flagged</motion.b> : null}</AnimatePresence>
        </span>
        <div className="quiet-actions">
          <label className="inline-field icon-field"><Ico name="sort" size={14} /><span className="sr-only">Sort</span><select id="levels-sort" aria-label="Sort" value={nav.sort} onChange={(event) => { setPage(0); onNav({ sort: event.target.value as LevelSort }); }}>
            {SORTS.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select></label>
          <LevelDisplayMenu display={display} onChange={setDisplay} />
          <button type="button" className="btn" disabled={!data?.levels.length} onClick={() => setSummary(true)}><Ico name="chart" size={14} /> Chart</button>
        </div>
      </div>
      <QueryRegion query={query} path={path} skeleton={<Skeleton kind="table" rows={8} columns={6} />}>
        {(result) => {
          if (!result.levels.length) {
            return <Empty title="No level data yet">Levels are read from events that start, complete, fail or restart a level, like “Started level 5”. Send some, or name yours in the event dictionary.</Empty>;
          }
          return (
            <>
              <LevelAnswer levels={result.levels} highlights={result.highlights} minimum={minimum} excludeReturners={nav.excludeReturners} outliers={everyone && difficulty.data?.available ? difficulty.data.levels : []} onJump={jumpTo} />
              <LevelSummary open={summary} onClose={() => setSummary(false)} query={chart} path={chartPath} minimum={minimum} dropFlag={display.dropFlag} quitFlag={display.quitFlag} firstSession={scope === 'first_session'} excludeReturners={nav.excludeReturners} onJump={jumpTo} onOpen={onOpen} />
              <div ref={box} className="table-wrap level-scroll levels-scroll" tabIndex={0} role="region" aria-label="Level results">
                <table className="levels-grid">
                  <thead><tr><th>Level</th>
                    {columns.started ? <Th icon="play">Started</Th> : null}
                    {columns.finished ? <Th icon="check">Finished</Th> : null}
                    {columns.drop ? <Th icon="trend" title={nav.excludeReturners ? "Share of starters who did not later start the next level and had no observed return session by the end of the date range" : "Share of starters who did not later start the next level in the date range"}>{nav.excludeReturners ? 'Drop · no return' : 'Drop'}</Th> : null}
                    {columns.failquit ? <Th icon="exit" title="Of the players who failed this level, the share who then did not pass it or play on">Failed → quit</Th> : null}
                    {columns.tries ? <Th icon="refresh">Tries / player</Th> : null}
                    {columns.fails ? <Th icon="alert" title="Times the level was failed. The small number with ↻ is how often it was restarted.">Fails</Th> : null}
                    {columns.time ? <Th icon="clock">Median time</Th> : null}
                  </tr></thead>
                  <tbody ref={body}>
                    {items.map(({ index, start }, position) => {
                      const gap = spacer(start - (items[position - 1]?.end ?? margin));
                      const row = rowAt(index);
                      return (
                      <Fragment key={index}>{gap}{row ? (
                      <tr data-index={index} ref={virtual.measureElement} data-level-row={row.level} className={`${highlight?.level === row.level ? 'level-highlight' : ''}`}
                        onClick={(event) => openRow(event, row.level)}
                        onPointerOver={(event) => { if (event.pointerType === 'mouse') void prefetch(drillPagePath(game, filters, scope, row.level, { group: levelDrillGroup(row), sort: 'exit_at', lastAction: null }, 0, nav.excludeReturners)); }}>
                        <td className="level-number-cell">
                          <Link to={gamePath(game, 'levels')} search={{ level: String(row.level) }} className="level-open" aria-label={`Open the players behind level ${row.level}`}>{row.level}</Link>
                          {row.low_sample ? <> <span className="level-sample-marker" role="img" aria-label={`Small sample: ${number(row.started)} of ${number(minimum)} players`} title={`Small sample: ${number(row.started)} players started; threshold is ${number(minimum)}`}>·</span></> : null}
                        </td>
                        {columns.started ? <td className="num">{number(row.started)}</td> : null}
                        {columns.finished ? <td className="num">{number(row.completed)}</td> : null}
                        {columns.drop ? <td className="num"><DropCell game={game} row={row} display={display} excludeReturners={nav.excludeReturners} /></td> : null}
                        {columns.failquit ? <td className="num"><FailQuitCell game={game} row={row} display={display} excludeReturners={nav.excludeReturners} /></td> : null}
                        {columns.tries ? <td className="num">{row.tries_per_player ?? '—'}</td> : null}
                        {columns.fails ? <td className="num">{row.restarts ? <span className="level-restarts" title={`${number(row.restarts)} restart${row.restarts === 1 ? '' : 's'}`}><Ico name="refresh" size={11} />{number(row.restarts)}</span> : null}<span className="level-fails">{number(row.fails)}</span></td> : null}
                        {columns.time ? <td className="num">{duration(row.median_seconds)}</td> : null}
                      </tr>
                      ) : spacer(ROW_HEIGHT)}</Fragment>
                      );
                    })}
                    {spacer(after)}
                  </tbody>
                </table>
              </div>
              <div className="table-foot levels-foot">
                <span id="levels-page-info" className="small muted" aria-live="polite">{loading ? 'Loading levels…' : shown < total ? `Showing ${number(shown)} of ${plural(total, 'level')}` : `All ${plural(total, 'level')}`}{result.context.low_sample_levels ? ` · a dot after a level means fewer than ${number(minimum)} players started it` : ''}</span>
                <div className="quiet-actions">
                  <label className="inline-field"><span className="sr-only">Levels added with each click</span><select id="levels-page-size" aria-label="Levels added with each click" value={nav.pageSize} onChange={(event) => { setPage(0); onNav({ pageSize: event.target.value as LevelPageSize }); }}>
                    {PAGE_SIZES.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
                  </select></label>
                  {failed ? <button type="button" className="btn" onClick={() => void failed.refetch()}>Retry loading levels</button> : more ? <button type="button" className="btn" id="levels-load-more" disabled={loading} onClick={() => setNextPage(current + 1)}>{more}</button> : null}
                </div>
              </div>
            </>
          );
        }}
      </QueryRegion>
    </section>
  );
}
