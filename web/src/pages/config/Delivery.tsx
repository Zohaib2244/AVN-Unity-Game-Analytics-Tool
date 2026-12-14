// Delivery: server receipts show what the endpoint returned; SDK reports show what launches used.
import { useMemo, useState, type ReactElement } from 'react';
import { Segmented } from '@avn/ui';
import { useRead } from '@/api';
import { Share } from '@/components/Share';
import { Metric, QueryRegion, Skeleton } from '@/components/feedback';
import { number } from '@/lib/format';
import { gameURL } from '@/lib/games';
import type { Game } from '@/lib/types';
import { DayChart } from '../overview/DailyChart';
import { sortVariables, type DeliveryVariable, type VariableSort } from './deliveryModel';

type Trend = { day: string; served: number; fresh: number; cached: number; default: number; failures: number; failure_reasons: Record<string, number>; server_served: number; server_missed: number };
type Dimension = { name: string; served: number; missed: number; failure_rate: number | null; latest_percent: number | null; latest: number };
type VariableStat = DeliveryVariable;
export type Stats = {
  days: number; published_version: number | null; totals: { served: number; players: number; missed: number; applied: number; client_failures: number };
  summary: string; trend: Trend[]; latency: { median_ms: number | null; p95_ms: number | null };
  variables: VariableStat[]; by_app_version: Dimension[]; by_platform: Dimension[];
  missed_breakdown: { client_failures: Record<string, number>; fallback_launches: Record<string, number>; server: Record<string, number> };
};
type SortKey = VariableSort;
const RANGES = [{ value: '7', label: '7 days' }, { value: '30', label: '30 days' }, { value: '90', label: '90 days' }];
const CHARTS = [{ value: 'served', label: 'SDK launches' }, { value: 'server_served', label: 'Server replies' }, { value: 'failures', label: 'Client failures' }];
const SOURCE_NAMES: Record<string, string> = { default: 'Built-in default', holdout: 'Test holdout' };
const FAILURE_HELP: Record<string, string> = {
  timeout: 'The request took too long. Check server response time and the SDK timeout.',
  offline: 'The device had no network. Cached values remain available at launch.',
  http_4xx: 'The server refused the request. Check the game key, feature switch and request fields.',
  http_5xx: 'The server failed the request. Check ingest logs and ClickHouse health.',
  bad_response: 'The response could not be read. Check SDK and server versions.',
  refused: 'The server refused a request. Check the game key and game status.',
  rate_limited: 'The player sent too many requests. Check refresh and retry timing.',
  error: 'The server hit an error. Check ingest logs and ClickHouse health.',
  'kill-switch': 'The config kill switch returned built-in values. Turn it off to resume delivery.',
  no_config: 'Nothing is published yet. Publish a config for the game.',
};

export function Delivery({ game }: { game: Game }): ReactElement {
  const [days, setDays] = useState('7');
  const [chart, setChart] = useState('served');
  const path = `${gameURL(game)}/remote-config/stats?days=${days}`;
  const query = useRead<Stats>(path);
  return <QueryRegion query={query} path={path} skeleton={<><Skeleton kind="stats" /><Skeleton kind="chart" /><Skeleton rows={5} columns={5} /></>}>
    {(stats) => <DeliveryReport stats={stats} days={days} chart={chart} onDays={setDays} onChart={setChart} />}
  </QueryRegion>;
}

export function DeliveryReport({ stats, days, chart, onDays, onChart }: { stats: Stats; days: string; chart: string; onDays: (days: string) => void; onChart: (chart: string) => void }): ReactElement {
  const [sort, setSort] = useState<{ key: SortKey; desc: boolean }>({ key: 'fetches', desc: true });
  const variables = useMemo(() => sortVariables(stats.variables, sort.key, sort.desc), [stats.variables, sort]);
  const trendKey = chart as 'served' | 'server_served' | 'failures';
  const totals = stats.totals;
  return <div className="rc-delivery">
    <div className="xp-answer-row"><p className="answer-line">{stats.summary}</p><Segmented label="Range" value={days} onChange={onDays} options={RANGES} /></div>
    {!totals.served && !totals.applied && !totals.missed ? <div className="rc-empty"><span>Publish a config and run a build with the SDK.</span></div> : <>
      <div className="kpis four">
        <Metric label="Served" value={number(totals.served)} note="successful server replies" />
        <Metric label="Players reached" value={number(totals.players)} note="unique players with a reply" />
        <Metric label="Missed" value={number(totals.missed)} note="refused or failed at the server" />
        <Metric label="Median fetch" value={stats.latency.median_ms == null ? '—' : `${stats.latency.median_ms.toFixed(1)} ms`} note={stats.latency.p95_ms == null ? 'from SDK launch reports' : `p95 ${stats.latency.p95_ms.toFixed(1)} ms`} />
      </div>
      <section className="panel">
        <div className="panel-header"><h2>Delivery by day</h2><Segmented label="Trend" value={chart} onChange={onChart} options={CHARTS} /></div>
        <div className="panel-body chart-wrap"><DayChart series={stats.trend.map((day) => ({ day: day.day, value: day[trendKey] }))} label={`${CHARTS.find((item) => item.value === chart)?.label ?? 'SDK launches'} per day`} tip={CHARTS.find((item) => item.value === chart)?.label ?? 'SDK launches'} /></div>
        <div className="rc-trend-sources" aria-label="SDK launch sources">
          {(['fresh', 'cached', 'default'] as const).map((source) => <span key={source}><b>{number(stats.trend.reduce((sum, day) => sum + day[source], 0))}</b> {source} launches</span>)}
          <span><b>{number(totals.client_failures)}</b> reported failures</span>
        </div>
      </section>
      <section className="panel">
        <div className="panel-header"><h2>Variables served</h2><span className="muted small">{number(variables.length)} keys</span></div>
        {variables.length ? <div className="rc-table-wrap"><table className="xp-table xp-stack rc-variable-table"><thead><tr>
          {([['key', 'Variable'], ['type', 'Type'], ['fetches', 'Fetches'], ['players', 'Players'], ['latest', 'Published change']] as Array<[SortKey, string]>).map(([key, label]) => <th key={key} aria-sort={sort.key === key ? sort.desc ? 'descending' : 'ascending' : 'none'} className={key === 'fetches' || key === 'players' ? 'num' : ''}><button type="button" className="rc-sort" onClick={() => setSort((current) => ({ key, desc: current.key === key ? !current.desc : true }))}>{label}</button></th>)}
          <th>Value mix</th></tr></thead><tbody>{variables.map((item) => <tr key={item.key}>
            <td data-label="Variable"><code>{item.key}</code></td><td data-label="Type">{item.type}</td>
            <td className="num" data-label="Fetches">{number(item.fetches)}</td><td className="num" data-label="Players">{number(item.players)}</td>
            <td data-label="Published change">{item.last_published_change ? `v${item.last_published_change.version}` : '—'}</td>
            <td data-label="Value mix"><ValueMix item={item} /></td>
          </tr>)}</tbody></table></div> : <p className="rc-table-empty">No variable values were served in this range.</p>}
      </section>
      <Missed stats={stats} />
      <section className="panel">
        <div className="panel-header"><h2>By app version</h2></div>
        <DimensionTable rows={stats.by_app_version} latestLabel="Latest config" />
      </section>
    </>}
  </div>;
}

function ValueMix({ item }: { item: VariableStat }): ReactElement {
  const total = item.fetches || 1;
  const entries = Object.entries(item.value_mix).sort((a, b) => b[1] - a[1]);
  return <div className="rc-mix"><div className="rc-mix-bar" aria-label="Value source mix">{entries.map(([source, count]) => { const category = source.split(':')[0] ?? source; return <span key={source} className={`rc-mix-part rc-mix-${category}`} style={{ width: `${count / total * 100}%` }} title={`${SOURCE_NAMES[category] ?? source}: ${number(count)}`} />; })}</div>
    <div className="rc-mix-counts">{entries.map(([source, count]) => <span key={source} title={source}><b>{number(count)}</b> {sourceLabel(source)}</span>)}</div>
  </div>;
}

function sourceLabel(source: string): string {
  if (SOURCE_NAMES[source]) return SOURCE_NAMES[source];
  const [category, ...parts] = source.split(':');
  const token = (value: string) => value.length > 16 ? value.slice(0, 8) : value;
  if (category === 'override') return `Override ${token(parts[0] ?? '')}`;
  if (category === 'test') return `Test arm ${parts.map(token).join(':')}`;
  return source;
}

function Missed({ stats }: { stats: Stats }): ReactElement {
  const entries = [
    ...Object.entries(stats.missed_breakdown.client_failures).map(([reason, count]) => ({ reason, count, kind: 'Client reported' })),
    ...Object.entries(stats.missed_breakdown.fallback_launches).map(([reason, count]) => ({ reason: `fallback:${reason}`, count, kind: 'Launch fallback' })),
    ...Object.entries(stats.missed_breakdown.server).map(([reason, count]) => ({ reason, count, kind: 'Server outcome' })),
  ].sort((a, b) => b.count - a.count);
  return <section className="panel">
    <div className="panel-header"><h2>Missed fetches</h2></div>
    {entries.length ? <table className="xp-table xp-stack"><thead><tr><th>Source</th><th>Reason</th><th className="num">Count</th><th>Next step</th></tr></thead><tbody>{entries.map((item) => {
      const reason = item.reason.startsWith('fallback:') ? item.reason.slice(9) : item.reason;
      const help = item.reason.startsWith('fallback:')
        ? reason === 'cached'
          ? 'The SDK used cached values instead of a fresh response at launch. Check client failure reasons and keep cached values enabled.'
          : 'The SDK used built-in defaults at launch. Check client failure reasons and confirm the config is published.'
        : FAILURE_HELP[reason] ?? 'Check the game key, feature switch and ingest logs.';
      return <tr key={`${item.kind}:${item.reason}`}><td data-label="Source">{item.kind}</td><td data-label="Reason">{reason.replace(/_/g, ' ')}</td><td className="num" data-label="Count">{number(item.count)}</td><td data-label="Next step">{help}</td></tr>;
    })}</tbody></table> : <p className="rc-table-empty">No missed fetches were reported in this range.</p>}
  </section>;
}

function DimensionTable({ rows, latestLabel }: { rows: Dimension[]; latestLabel: string }): ReactElement {
  return rows.length ? <div className="rc-table-wrap"><table className="xp-table xp-stack"><thead><tr><th>App version</th><th className="num">Served</th><th className="num">Missed</th><th className="num">Failure rate</th><th className="num">{latestLabel}</th></tr></thead><tbody>{rows.map((row) => <tr key={row.name}>
    <td data-label="App version">{row.name}</td><td className="num" data-label="Served">{number(row.served)}</td><td className="num" data-label="Missed">{number(row.missed)}</td>
    <td className="num" data-label="Failure rate"><Share part={row.missed} whole={row.served + row.missed} unit="launches" /></td>
    <td className="num" data-label={latestLabel}><Share part={row.latest} percent={row.latest_percent} whole={row.served} unit="launches" /></td>
  </tr>)}</tbody></table></div> : <p className="rc-table-empty">No app versions have config requests yet.</p>;
}
