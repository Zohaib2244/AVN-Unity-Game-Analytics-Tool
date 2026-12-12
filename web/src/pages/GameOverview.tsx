// A game's home: is it healthy compared with the period before? Four numbers with their change, activity
// per day with releases marked beside "Needs a look", who's playing, and the rest behind a fold.
import { useEffect, useState, useSyncExternalStore, type ReactElement } from 'react';
import { Link } from '@tanstack/react-router';
import { Freshness, Segmented, Tag } from '@avn/ui';
import { freshness, markFresh, refreshAll, useRead } from '@/api';
import { addDays, duration, number, percent } from '@/lib/format';
import { DIMENSION_LABELS, filterQuery, type Dimension } from '@/lib/filters';
import { gamePath, gameURL } from '@/lib/games';
import type { Game, OverviewMeasure, OverviewSummary, RetentionResult } from '@/lib/types';
import { FilterBar, useFilters } from '@/components/Filters';
import { Heading, Metric, QueryRegion, Skeleton } from '@/components/feedback';
import { DoraScene, NightScene } from '@/components/flavour';
import { Ico } from '@/components/icons';
import { ActiveUsers } from './overview/ActiveUsers';
import { BreakdownTable } from './overview/BreakdownTable';
import { DailyChart } from './overview/DailyChart';
import { useMappingLook } from './overview/MappingNotice';
import { StandardNotice } from './event-setup/StandardNotice';
import { PinnedReports } from './overview/Pinned';
import { SetupChecklist, useFacts } from './overview/Setup';
import { dailyAverage, fromFirstData, percentChange, pointChange, previousRange, releaseMarks, type Change } from './overview/headline';
import { dailySeries, toggleValue } from './overview/maths';
import { RememberedDetails } from '@/components/Disclosure';
import type { History } from './history/model';

const MEASURES: Array<{ value: OverviewMeasure; label: string }> = [{ value: 'players', label: 'Players' }, { value: 'sessions', label: 'Sessions' }, { value: 'events', label: 'Events' }];
/** Phones deliver late, so today and yesterday can still gain events. */
const mayChange = (lastDay: string): boolean => lastDay >= addDays(new Date().toISOString().slice(0, 10), -1);
const TABS = (['country', 'app_version', 'platform'] satisfies Dimension[]).map((key) => ({ value: key as Dimension, label: DIMENSION_LABELS[key].replace('Device platform', 'Platform').replace('App version', 'Version') }));

/** "Up 12% on the 30 days before": colour never says it alone. */
function Against({ change, unit }: { change: Change | null; unit: '%' | ' pts' }): ReactElement {
  if (!change) return <span className="muted">Nothing earlier to compare</span>;
  if (change.direction === 'same') return <span>Same as before</span>;
  return <span className={`d ${change.direction}`}>{change.direction === 'up' ? 'Up' : 'Down'} {change.amount}{unit}</span>;
}

export function GameOverviewPage({ game }: { game: Game }): ReactElement {
  const [state, onChange] = useFilters(game, true);
  const [measure, setMeasure] = useState<OverviewMeasure>('players');
  const [dimension, setDimension] = useState<Dimension>('country');
  const before = previousRange(state.range);
  const earlier = { ...state, range: { ...state.range, ...before } };
  const path = `${gameURL(game)}/insights/summary?${filterQuery(state)}`;
  const query = useRead<OverviewSummary>(path);
  const data = query.data;
  const previous = useRead<OverviewSummary>(`${gameURL(game)}/insights/summary?${filterQuery(earlier)}`).data;
  const retention = useRead<RetentionResult>(`${gameURL(game)}/insights/retention?${filterQuery(state)}`).data;
  const retentionBefore = useRead<RetentionResult>(`${gameURL(game)}/insights/retention?${filterQuery(earlier)}`).data;
  const history = useRead<History>(`${gameURL(game)}/history`).data;
  const facts = useFacts(game);
  const updated = useSyncExternalStore(freshness.subscribe, freshness.get, freshness.get);
  useEffect(() => { if (data) markFresh(); }, [data]);
  const loading = data === undefined && !query.isError;
  // A breakdown value clicked once filters to it; clicked again removes the filter. Picking builds by hand
  // means the dashboard no longer follows the latest build.
  const toggle = (key: Dimension, value: string) => onChange((s) => { const list = toggleValue(s[key], value); return { ...s, [key]: list, ...(key === 'app_version' ? { versionMode: list.length ? 'custom' : 'all' } : {}) }; });
  const active = data?.active;
  const context = data?.context;
  const mapping = useMappingLook(game);
  // The chart starts where the data does, so days before a launch are not drawn as empty days.
  const started = data ? fromFirstData(dailySeries(data.days, state.range, 'events'))[0]?.day : undefined;
  const chartRange = { from: started ?? state.range.from, to: state.range.to };
  const releases = releaseMarks((history?.entries ?? []).flatMap((entry) => (entry.type === 'build' ? [entry] : [])), chartRange);
  const looks = data ? [
    context?.low_sample ? { kind: 'warn' as const, tag: 'Sample', title: 'Small sample', note: `${number(data.players || 0)} of ${number(context.minimum_players)} players` } : null,
    context?.anonymous_events ? { kind: 'warn' as const, tag: 'Data', title: `${number(context.anonymous_events)} event${context.anonymous_events === 1 ? '' : 's'} without a player ID`, note: 'They do not count toward players.' } : null,
  ].filter((item) => item !== null) : [];
  return (
    <>
      <Heading title={game.name} actions={<Link className="button" to={gamePath(game, 'exports')}><Ico name="export" size={15} /> Export data</Link>} />
      {game.archived_at ? <div className="archived-banner"><Ico name="lock" size={18} /><div><strong>Archived.</strong> Collection is paused for this platform.</div><Link className="button" to={gamePath(game, 'settings')}>Game settings</Link></div> : null}
      <StandardNotice game={game} />
      <FilterBar playerGroups game={game} state={state} onChange={onChange} context={data ? { ...data.context, players: data.players } : undefined} />
      {data ? <SetupChecklist game={game} data={data} facts={facts} /> : null}
      <PinnedReports game={game} />
      <QueryRegion query={query} path={path} skeleton={<Skeleton kind="stats" />}>
        {(summary) => {
          const perPlayer = (from?: OverviewSummary) => (from?.playtime.players ? from.playtime.play_seconds / from.playtime.players : null);
          const average = (from: OverviewSummary | undefined, range: { from: string; to: string }) => (from ? dailyAverage(dailySeries(from.days, range, 'players')) : null);
          const daily = average(summary, state.range);
          const back = retention?.aggregate['1'];
          const small = !!back && back.cohort_players < (retention?.context.minimum_players ?? 0);
          // A share is compared only when both periods have enough players to mean something.
          const share = (from?: RetentionResult) => (from && from.aggregate['1'] && from.aggregate['1'].cohort_players >= from.context.minimum_players ? from.aggregate['1'].percent : null);
          return (
            <div className="kpis">
              <Metric label="Daily players" value={daily == null ? '—' : number(Math.round(daily))} note={<Against change={percentChange(daily, average(previous, before))} unit="%" />} />
              <Metric label="New players" value={number(summary.new_players)} note={<Against change={percentChange(summary.new_players, previous?.new_players ?? null)} unit="%" />} />
              <Metric label="Came back day 1" value={!back?.cohort_players ? '—' : small ? `${number(back.players)} of ${number(back.cohort_players)}` : percent(back.percent ?? 0)}
                note={!back ? null : !back.cohort_players ? <span className="muted">No full day after a first start yet</span> : small ? <span className="muted">Too few players for a share</span> : <>{number(back.players)} of {number(back.cohort_players)} · <Against change={pointChange(share(retention), share(retentionBefore))} unit=" pts" /></>} />
              <Metric label="Playtime per player" value={duration(perPlayer(summary))} note={<Against change={percentChange(perPlayer(summary), perPlayer(previous))} unit="%" />} />
            </div>
          );
        }}
      </QueryRegion>
      <div className="split">
        <section className="panel">
          <div className="panel-header">
            <div><h2 title={mayChange(state.range.to) ? 'Recent data may still change' : undefined}>Activity per day</h2></div>
            <div className="quiet-actions"><Freshness updatedAt={updated} refreshing={query.isFetching} onRefresh={() => void refreshAll()} /><Segmented label="Measure" value={measure} onChange={setMeasure} options={MEASURES} /></div>
          </div>
          <div className="panel-body chart-wrap">
            {loading ? <Skeleton kind="chart" /> : data ? (data.events ? <DailyChart days={data.days} range={chartRange} measure={measure} releases={releases} /> : <div className="empty-scene"><NightScene /><p>No events with these filters and days.</p></div>) : null}
          </div>
        </section>
        <section className="panel">
          <div className="panel-header"><h2>Needs a look</h2></div>
          {/* A mapping problem is something to look at, so it lives here rather than in a banner above a panel saying all is well. */}
          {mapping ? <div className="look look-action"><Tag kind="warn">Setup</Tag><div><b>Mappings need attention</b><span className="s">{mapping.text} If your game has no levels, dismiss this.</span><span className="look-buttons"><Link className="btn sm" to={gamePath(game, 'event-setup')} hash="mappings">Open event setup</Link><button type="button" className="btn sm ghost" onClick={mapping.dismiss}>Dismiss</button></span></div></div> : null}
          {data ? (looks.length || mapping
            ? looks.map((item) => <div key={item.tag} className="look"><Tag kind={item.kind}>{item.tag}</Tag><div><b>{item.title}</b><span className="s">{item.note}</span></div></div>)
            : <div className="empty-scene"><DoraScene /><p>Nothing needs a look in this range. Dora is asleep on the monitor.</p></div>) : null}
        </section>
      </div>
      <section className="panel whos-playing">
        <div className="panel-header"><h2>Who’s playing</h2><Segmented label="Break down by" value={dimension} onChange={setDimension} options={TABS} /></div>
        {loading ? <Skeleton rows={5} columns={3} /> : data ? <BreakdownTable dimension={dimension} rows={data.breakdowns[dimension] || []} total={data.players} chosen={state[dimension]} onToggle={toggle} /> : null}
      </section>
      {data?.events && active ? (
        <RememberedDetails storageKey="avn-overview" name="more-numbers" className="panel more-numbers" summary={<><span>More numbers</span><Ico name="chevron" size={16} /></>}>
          <ActiveUsers active={active} />
        </RememberedDetails>
      ) : null}
    </>
  );
}
