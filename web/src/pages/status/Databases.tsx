import { useEffect, useRef, useState, type ReactElement, type ReactNode } from 'react';
import { Tag } from '@avn/ui';
import { Empty, QueryRegion, Skeleton } from '@/components/feedback';
import { Sparkline } from '@/components/Sparkline';
import { displayDate, duration, number, platformLabel, shortDay } from '@/lib/format';
import {
  checkedDay, databaseBytes, dataDays, decimal, gameName, growthText, untilFull,
  useDatabaseHealth, warningLines, type Database, type DatabaseHealth,
} from './model';

const WORKER_STATE = {
  running: 'Running',
  catching_up: 'Catching up',
  starting: 'Starting',
  stopping: 'Stopping',
  stopped: 'Stopped',
  unavailable: 'Unavailable',
};
const PAGE_SIZE = 8;

function ServerReadings({ data, names }: { data: DatabaseHealth; names: Map<string, string> }): ReactElement {
  const { disk, memory, load, worker } = data;
  const days = disk.days_until_full;
  return (
    <dl className="database-readings">
      <div><dt>Disk free</dt><dd><b>{databaseBytes(disk.free_bytes)}</b> of {databaseBytes(disk.total_bytes)}</dd>
        <dd className="muted">{untilFull(days)}</dd>
      </div>
      {data.games.some(({ retention }) => retention && (retention.days || retention.rows_deleted)) ? (
        <div><dt>Archive directory</dt><dd>{data.archive_directory_reason ?? (data.archive_directory_missing ? 'Missing' : 'Configured')}</dd></div>
      ) : null}
      <div><dt>Memory available</dt><dd>{memory ? <><b>{databaseBytes(memory.available_bytes)}</b> of {databaseBytes(memory.total_bytes)}</> : 'Unavailable'}</dd></div>
      <div><dt>Load (1 / 5 / 15 min)</dt><dd>{load ? <b>{load.map(decimal).join(' / ')}</b> : 'Unavailable'}</dd></div>
      <div><dt>Analytics worker</dt><dd>{WORKER_STATE[worker.state]}</dd>
        {worker.job ? <dd className="muted">
          {worker.game_id && names.has(worker.game_id) ? `${names.get(worker.game_id)} · ` : ''}
          {worker.job}{worker.job_age_seconds !== null ? ` · ${duration(worker.job_age_seconds)}` : ''}
        </dd> : null}
      </div>
    </dl>
  );
}

type Column = {
  label: string;
  definition: string;
  show: (game: Database) => boolean;
  value: (game: Database) => ReactNode;
};

const COLUMNS: Column[] = [
  { label: 'File', definition: 'Current size of the main SQLite file', show: () => true, value: (game) => databaseBytes(game.file_bytes) },
  { label: 'WAL', definition: 'Current size of the SQLite write-ahead log', show: (game) => game.wal_bytes !== null && game.wal_bytes > 0, value: (game) => databaseBytes(game.wal_bytes) },
  { label: 'Free inside', definition: 'Space SQLite can reuse inside the database at the last daily check', show: (game) => (game.snapshot?.free_bytes ?? 0) > 0, value: (game) => databaseBytes(game.snapshot?.free_bytes ?? null) },
  { label: 'Events/day', definition: 'Average accepted arrivals on the previous seven complete UTC days', show: (game) => game.snapshot?.events_per_day != null, value: (game) => game.snapshot?.events_per_day != null ? decimal(game.snapshot.events_per_day) : '—' },
  { label: 'Days of data', definition: 'Calendar days from the earliest to the latest event received, inclusive (UTC)', show: (game) => dataDays(game.snapshot) !== null, value: (game) => dataDays(game.snapshot) ?? '—' },
  { label: 'Growth/day', definition: 'Change in file and WAL bytes per day between daily checks within the last week', show: (game) => game.growth_bytes_per_day !== null, value: (game) => growthText(game.growth_bytes_per_day) },
  { label: 'Disk trend', definition: 'File plus WAL bytes at daily checks in the last week', show: (game) => game.history.length > 1,
    value: (game) => {
      const first = game.history[0];
      const last = game.history.at(-1);
      if (!first || !last || game.history.length < 2) return '—';
      const label = `${gameName(game)} disk use, ${databaseBytes(first.bytes)} on ${shortDay(first.date)} to ${databaseBytes(last.bytes)} on ${shortDay(last.date)}`;
      return <span title={label}><Sparkline values={game.history.map((point) => point.bytes)} label={label} /></span>;
    },
  },
  { label: 'Retention', definition: 'Days of raw events kept in SQLite, by receive time', show: (game) => Boolean(game.retention?.days),
    value: (game) => game.retention?.reason ? <span title={game.retention.reason} aria-label={`Paused. ${game.retention.reason}`}>Paused</span> : game.retention?.days ? `${number(game.retention.days)} days` : 'Off',
  },
  { label: 'Archive month', definition: 'Latest UTC receive month archived', show: (game) => Boolean(game.retention?.last_month), value: (game) => game.retention?.last_month ?? '—' },
  { label: 'Rows deleted', definition: 'Events removed from SQLite after archive verification', show: (game) => Boolean(game.retention?.rows_deleted), value: (game) => number(game.retention?.rows_deleted ?? 0) },
];

function DatabasesTable({ data, checked }: { data: DatabaseHealth; checked: string | null }): ReactElement {
  const [requestedPage, setPage] = useState(0);
  const lastPage = Math.ceil(data.games.length / PAGE_SIZE) - 1;
  const page = Math.min(requestedPage, lastPage);
  const start = page * PAGE_SIZE;
  const games = data.games.slice(start, start + PAGE_SIZE);
  // A column hidden because it is empty everywhere is said once, in the File column's definition.
  const hidden = [
    ...(data.games.every((game) => !game.wal_bytes) ? ['No WAL space in use.'] : []),
    ...(data.games.every((game) => game.snapshot?.free_bytes === 0) ? ['No reusable space inside the files.'] : []),
  ];
  const columns = COLUMNS.filter((column) => data.games.some(column.show))
    .map((column) => column.label === 'File' && hidden.length ? { ...column, definition: [column.definition + '.', ...hidden].join(' ') } : column);
  return (
    <>
      <table className="database-table" role="table" aria-label="Game databases by total size">
        <thead role="rowgroup"><tr role="row">
          <th scope="col" role="columnheader">Game</th>
          {columns.map((column) => <th key={column.label} scope="col" role="columnheader" className="num" title={column.definition}>{column.label}</th>)}
        </tr></thead>
        <tbody role="rowgroup">{games.map((game) => (
          <tr key={game.id} role="row">
            <th scope="row" role="rowheader">
              <strong>{game.name}</strong>
              <small>{platformLabel(game.platform)}{game.snapshot && game.snapshot.date !== checked ? ` · Checked ${shortDay(game.snapshot.date)}` : ''}</small>
            </th>
            {columns.map((column) => <td key={column.label} role="cell" className="num" title={column.definition}>
              <span className="database-mobile-label" aria-hidden="true" data-label={column.label} />
              {column.value(game)}
            </td>)}
          </tr>
        ))}</tbody>
      </table>
      {lastPage > 0 ? <nav className="database-pagination" aria-label="Databases table pages">
        <span className="muted" aria-live="polite">{start + 1}–{start + games.length} of {data.games.length} databases</span>
        <button className="button" type="button" disabled={page === 0} onClick={() => setPage(page - 1)}>Previous</button>
        <button className="button" type="button" disabled={page === lastPage} onClick={() => setPage(page + 1)}>Next</button>
      </nav> : null}
    </>
  );
}

/** Server status › Databases. `highlight` holds the games a Games card's warning chip came from. */
export function Databases({ highlight = [] }: { highlight?: string[] }): ReactElement {
  const query = useDatabaseHealth(true);
  const checked = query.data ? checkedDay(query.data.games) : null;
  const warningList = useRef<HTMLUListElement>(null);
  const hasData = !!query.data;
  const target = highlight.join(',');
  useEffect(() => {
    if (!hasData || !target) return;
    warningList.current?.querySelector('.highlighted')?.scrollIntoView({ block: 'center', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
  }, [hasData, target]);
  return (
    <section className="panel database-panel" id="databases" aria-labelledby="database-heading">
      <div className="panel-header">
        <h2 id="database-heading">Databases</h2>
        {query.data ? <span className="muted database-checked">{query.data.games.length ? checked ? `Checked ${shortDay(checked)}` : 'Waiting for the first daily check' : ''}</span> : null}
      </div>
      <QueryRegion query={query} note={false} skeleton={<Skeleton rows={3} />}>
        {(data) => {
          const names = new Map(data.games.map((game) => [game.id, gameName(game)]));
          const lines = warningLines(data.warnings, names);
          for (const game of data.games) {
            for (const [kind, reason] of Object.entries(game.retention?.problems ?? {})) {
              lines.push({ key: `${game.id}-${kind}`, gameId: game.id, text: `${gameName(game)} · ${reason}` });
            }
          }
          return (
            <>
              {query.isError ? <p className="database-stale muted" role="status">Last checked {displayDate(data.now)}</p> : null}
              {lines.length ? (
                <div className="database-warnings">
                  <h3><Tag kind="warn">Warnings</Tag></h3>
                  <ul ref={warningList} aria-label="Database warnings">
                    {lines.map((line) => (
                      <li key={line.key} className={line.gameId && highlight.includes(line.gameId) ? 'highlighted' : undefined}>{line.text}</li>
                    ))}
                  </ul>
                </div>
              ) : null}
              <ServerReadings data={data} names={names} />
              {data.games.length ? <DatabasesTable data={data} checked={checked} /> : <Empty title="No game databases yet" />}
            </>
          );
        }}
      </QueryRegion>
    </section>
  );
}
