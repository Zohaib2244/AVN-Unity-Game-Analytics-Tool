import { useEffect, useState, type ReactNode } from 'react';
import { Link, useNavigate, useSearch } from '@tanstack/react-router';
import { Button, Definition, Segmented } from '@avn/ui';
import { useRead } from '@/api';
import { useSession } from '@/app/session';
import { Empty, Heading, QueryRegion, Spinner } from '@/components/feedback';
import { number, plural } from '@/lib/format';
import { dayRanges, gameLabel, surfaceLabel, taskLabel, usageFindings, visibleOutcomes, type Surface, type UsageRead, type UsageReport } from './usage/model';

const DEFAULT_DAYS = 30;
/** AVN_USAGE_DAYS's default (config.py). */
const DEFAULT_KEEP_DAYS = 45;
const views = [
  { value: 'activity', label: 'Activity' },
  { value: 'speed', label: 'Speed' },
  { value: 'failures', label: 'Failures' },
  { value: 'sources', label: 'Sources' },
] as const;

type View = typeof views[number]['value'];
type Column = { label: string; definition?: string };

export function UsagePage() {
  const { me } = useSession();
  const search = useSearch({ strict: false });
  const navigate = useNavigate();
  const asked = Number(search.days);
  const view = views.find((option) => option.value === search.view)?.value ?? 'activity';
  // Only ranges inside the days accounts and keys are kept, so every table covers the same days. Until the
  // first answer says how long that is, the server's default stands in, so the control doesn't jump.
  const [keepDays, setKeepDays] = useState(DEFAULT_KEEP_DAYS);
  const ranges = dayRanges(keepDays);
  const days = Number.isInteger(asked) && asked > 0 && asked <= keepDays ? asked : Math.min(DEFAULT_DAYS, keepDays);
  const path = `/v1/usage?days=${days}`;
  const query = useRead<UsageReport>(me.can_manage_team ? path : null);
  const kept = query.data?.keep_days;
  useEffect(() => { if (kept !== undefined) setKeepDays(kept); }, [kept]);
  if (!me.can_manage_team) return (
    <>
      <Heading title="Usage" />
      <Empty title="Admin access required" action={<Link className="button" to="/">Back to games</Link>} />
    </>
  );
  const choose = (next: { days?: string; view?: View }) => {
    void navigate({ to: '/usage', search: { days: String(days), view, ...next }, resetScroll: false });
  };
  const options = ranges.map((value) => ({ value: String(value), label: `${value} days` }));
  return (
    <div className="usage-page">
      <Heading title="Usage" actions={
        <Segmented options={options} value={String(days)} onChange={(value) => choose({ days: value })} label="Usage date range" />
      } />
      <QueryRegion query={query} note={false} skeleton={<UsageSkeleton />}>
        {(data) => data.totals.count ? (
          <>
            <section className="panel panel-body usage-answer" aria-label="Usage summary">
              <p><strong>{number(data.totals.count)}</strong> {data.totals.count === 1 ? 'read' : 'reads'}</p>
              <ul>{usageFindings(data, view).map((finding) => <li key={finding}>{finding}</li>)}</ul>
              {data.totals.background ? <p className="usage-background muted">
                <Definition term={`${plural(data.totals.background, 'automatic refresh', 'automatic refreshes')} not counted`}>
                  Reads a page repeated by itself to stay live. Speed and Failures still list them, as Automatic refresh.
                </Definition>
              </p> : null}
            </section>
            <Segmented options={[...views]} value={view} onChange={(value) => choose({ view: value })} label="Usage breakdown" />
            {view === 'activity' ? <Activity data={data} /> : <Diagnostics data={data} view={view} />}
          </>
        ) : <Empty title="No usage in these days" />}
      </QueryRegion>
    </div>
  );
}

function UsageTable({ title, definition, first, columns, rows }: {
  title: string;
  definition?: string;
  first: string;
  columns: Column[];
  rows: { id: string; name: ReactNode; values: ReactNode[] }[];
}) {
  const [expanded, setExpanded] = useState(false);
  const shown = rows.slice(0, expanded ? 60 : 8);
  if (!rows.length) return null;
  return (
    <section className="panel">
      <div className="panel-header"><h2>{definition ? <Definition term={title}>{definition}</Definition> : title}</h2></div>
      <div className="table-wrap">
        <table className="usage-table" aria-label={title}>
          <thead><tr>
            <th scope="col">{first}</th>
            {columns.map(({ label, definition }) => (
              <th scope="col" className="num" key={label}>
                {definition ? <Definition term={label}>{definition}</Definition> : label}
              </th>
            ))}
          </tr></thead>
          <tbody>{shown.map(({ id, name, values }) => (
            <tr key={id}>
              <td>{name}</td>
              {values.map((value, index) => <td className="num" key={columns[index]!.label}>{value}</td>)}
            </tr>
          ))}</tbody>
        </table>
      </div>
      {rows.length > 8 ? <div className="usage-more">
        <Button size="sm" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          {expanded ? 'Show fewer' : rows.length > 60 ? 'Show top 60' : `Show all ${number(rows.length)}`}
        </Button>
      </div> : null}
    </section>
  );
}

/** What was read; the second line names the game and any surface other than Pages (most reads are pages). */
function task(what: string, surface: Surface, game?: string) {
  const detail = [game, surface !== 'page' ? surfaceLabel[surface] : null].filter(Boolean).join(' · ');
  return <><span title={what}>{taskLabel(what)}</span>{detail ? <small>{detail}</small> : null}</>;
}

const skeletonRows = (rows: number) => (
  <div className="skeleton-rows">{Array.from({ length: rows }, (_, row) => <div key={row} className="skeleton-row"><span className="skeleton-line" /><span className="skeleton-line" /></div>)}</div>
);

/** The summary and the two tables in their places, with one loading indicator. */
function UsageSkeleton() {
  return (
    <>
      <section className="panel panel-body usage-answer"><Spinner label="Reading usage…" /></section>
      <div className="usage-tables" aria-hidden="true">
        <section className="panel">{skeletonRows(6)}</section>
        <section className="panel">{skeletonRows(6)}</section>
      </div>
    </>
  );
}

function Activity({ data }: { data: UsageReport }) {
  const reads = [{ label: 'Reads' }];
  const mostReads = data.by_surface[0]?.count ?? 1;
  const panels: { rows: number; node: ReactNode }[] = [
    { rows: tableRows(data.by_what.length), node: <UsageTable key="what" title="By page or tool" first="Read" columns={reads}
      rows={data.by_what.map((row) => ({
        id: `${row.surface}/${row.what}`, name: task(row.what, row.surface), values: [number(row.count)],
      }))} /> },
    { rows: tableRows(data.by_game.length), node: <UsageTable key="game" title="By game" first="Game" columns={reads}
      rows={data.by_game.map((row) => ({ id: row.game_id, name: gameLabel(row.name, row.platform), values: [number(row.count)] }))} /> },
    // With one surface, its bar would only repeat the total.
    ...(data.by_surface.length > 1 ? [{ rows: data.by_surface.length + 2, node: (
      <section key="surface" className="panel" aria-labelledby="usage-by-surface">
        <div className="panel-header"><h2 id="usage-by-surface">Reads by surface</h2></div>
        <div className="panel-body rank-list">
          {data.by_surface.map(({ surface, count }) => (
            <div key={surface} className="rank-row usage-surface-row">
              <span>{surfaceLabel[surface]}</span>
              <span className="rank-track" aria-hidden="true"><i style={{ width: `${100 * count / mostReads}%` }} /></span>
              <span className="mono">{number(count)}</span>
            </div>
          ))}
        </div>
      </section>
    ) }] : []),
  ];
  // Each panel goes to the shorter column, in order, so the two columns end close together.
  // In one column (narrow screens) the columns dissolve and `order` keeps the panels in this order.
  const columns: { rows: number; nodes: ReactNode[] }[] = [{ rows: 0, nodes: [] }, { rows: 0, nodes: [] }];
  panels.forEach((panel, order) => {
    if (!panel.rows) return;
    const column = columns[0]!.rows <= columns[1]!.rows ? columns[0]! : columns[1]!;
    column.rows += panel.rows;
    column.nodes.push(<div key={order} className="usage-slot" style={{ order }}>{panel.node}</div>);
  });
  // Accounts go full width below both columns: Show all lengthens them, which would leave the other column empty.
  return (
    <div className="usage-tables">
      {columns.map((column, index) => <div key={index} className="usage-column">{column.nodes}</div>)}
      <div className="usage-slot usage-wide" style={{ order: panels.length }}>
        <UsageTable title="By account or key" first="Actor" columns={reads}
          definition={`Account and key names are kept for ${data.keep_days} days.`}
          rows={data.actors.map((row) => ({
            id: `${row.surface}/${row.actor}`,
            name: <>{row.actor}<small>{row.surface !== 'page' ? `${surfaceLabel[row.surface]} · ` : ''}{taskLabel(row.what)} most often</small></>,
            values: [number(row.count)],
          }))} />
      </div>
    </div>
  );
}

/** About how tall a table panel is, in rows: its header, up to eight rows and the Show all button. */
const tableRows = (count: number) => count ? Math.min(count, 8) + 2 + (count > 8 ? 1 : 0) : 0;

function Diagnostics({ data, view }: { data: UsageReport; view: Exclude<View, 'activity'> }) {
  if (view === 'speed') {
    const details = data.slowest.some((row) => row.p95_ms != null);
    const daily = data.slowest.some((row) => row.daily_p95_ms != null);
    const columns = [
      ...(details ? [{ label: '95% within (ms)', definition: '95% of detailed reads finished within this time.' }] : []),
      ...(daily ? [{ label: 'Peak daily p95 (ms)', definition: 'Highest archived daily p95 across sources and outcomes.' }] : []),
    ];
    return <UsageTable title="Slowest reads" first="Read" columns={columns}
      rows={data.slowest.map((row) => diagnosticRow(row, [
        ...(details ? [row.p95_ms == null ? '—' : number(row.p95_ms)] : []),
        ...(daily ? [row.daily_p95_ms == null ? '—' : number(row.daily_p95_ms)] : []),
      ]))} />;
  }
  if (view === 'failures') {
    const fields = visibleOutcomes(data.failing);
    return fields.length ? <UsageTable title="Failed reads" first="Read" columns={fields}
      rows={data.failing.map((row) => diagnosticRow(row, fields.map(({ key }) => number(row.failures?.[key] ?? 0))))} />
      : <Empty title="No failed reads" />;
  }
  const facts = data.reads_events.some((row) => row.facts);
  const raw = data.reads_events.some((row) => row.raw);
  return facts || raw ? <UsageTable title="Reads from events" first="Read" columns={[
    ...(facts ? [{ label: 'Facts', definition: 'Reads from the per-event analytics facts.' }] : []),
    ...(raw ? [{ label: 'Raw', definition: 'Reads from the original event rows.' }] : []),
  ]}
    rows={data.reads_events.map((row) => diagnosticRow(row, [
      ...(facts ? [number(row.facts ?? 0)] : []), ...(raw ? [number(row.raw ?? 0)] : []),
    ]))} />
    : <Empty title="No reads marked as facts or raw events" />;
}

function diagnosticRow(row: UsageRead, values: ReactNode[]) {
  return {
    id: `${row.game_id}/${row.surface}/${row.what}`,
    name: task(row.what, row.surface, gameLabel(row.game, row.platform)),
    values,
  };
}
