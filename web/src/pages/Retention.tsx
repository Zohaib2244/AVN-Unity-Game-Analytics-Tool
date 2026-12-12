// Do new players come back? Day 1, 3 and 7 up top, then every first day against every later day,
// then two builds side by side.
import { useState, type CSSProperties, type ReactElement } from 'react';
import { useRead } from '@/api';
import { number, shortDay } from '@/lib/format';
import { filterQuery, type ActiveFilters, type Facets } from '@/lib/filters';
import { gameURL } from '@/lib/games';
import type { Game, RetentionResult } from '@/lib/types';
import { FilterBar, facetsPath, useFilters } from '@/components/Filters';
import { Heading, Metric, QueryRegion, Skeleton } from '@/components/feedback';
import { NightScene } from '@/components/flavour';
import { Pick } from '@/components/Pick';
import { HEADLINE_DAYS, cell, figure, reachedDays } from './retention/model';

const retentionPath = (game: Game, state: ActiveFilters): string => `${gameURL(game)}/insights/retention?${filterQuery(state)}`;

function Grid({ result }: { result: RetentionResult }): ReactElement {
  const days = reachedDays(result);
  const minimum = result.context.minimum_players;
  return (
    <div className="table-wrap">
      <table className="compact-table ret-table">
        <thead><tr><th>First day</th><th className="num">Players</th>{days.map((day) => <th key={day} className="num">Day {day}</th>)}</tr></thead>
        <tbody>
          {[...result.cohorts].reverse().map((cohort) => (
            <tr key={cohort.day}>
              <td>{shortDay(cohort.day)}</td>
              <td className="num">{number(cohort.players)}</td>
              {days.map((day) => {
                const item = cell(cohort, day, minimum);
                return (
                  <td key={day} className="num">
                    {item.kind === 'waiting'
                      ? <span className="muted" title={`Day ${day} is not over yet for these players`}>—</span>
                      : <span className={`ret-cell${item.kind === 'few' ? ' few' : ''}`} style={{ '--h': item.heat } as CSSProperties} title={item.title}>{item.text}</span>}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** The same filters, one build at a time. */
function Compare({ game, state, versions }: { game: Game; state: ActiveFilters; versions: string[] }): ReactElement {
  const [chosen, setChosen] = useState<[string, string] | null>(null);
  const [first, second] = chosen ?? [versions[1]!, versions[0]!];
  const only = (version: string): ActiveFilters => ({ ...state, app_version: [version], exclude: { ...state.exclude, app_version: [] } });
  const a = useRead<RetentionResult>(retentionPath(game, only(first))).data;
  const b = useRead<RetentionResult>(retentionPath(game, only(second))).data;
  const options = versions.map((version) => ({ value: version, label: version }));
  const shown = (result: RetentionResult | undefined, day: number) => (result ? figure(result.aggregate[String(day)], result.context.minimum_players, day) : null);
  return (
    <section className="panel">
      <div className="panel-header"><h2>Compare two builds</h2></div>
      <div className="table-wrap">
        <table className="compact-table ret-compare">
          <thead>
            <tr>
              <th>Came back on</th>
              <th className="num"><Pick label="First build" plain value={first} options={options} onChange={(value) => setChosen([value, second])} /></th>
              <th className="num"><Pick label="Second build" plain value={second} options={options} onChange={(value) => setChosen([first, value])} /></th>
            </tr>
          </thead>
          <tbody>
            {HEADLINE_DAYS.map((day) => (
              <tr key={day}>
                <td>Day {day}</td>
                {[shown(a, day), shown(b, day)].map((item, index) => (
                  <td key={index} className="num">{item ? <span className={item.few ? 'muted' : undefined} title={item.note}>{item.value}</span> : '…'}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="foot-note">A player counts from their first day on a build, so people who updated count again on the new one.</p>
    </section>
  );
}

export function RetentionPage({ game }: { game: Game }): ReactElement {
  const [state, onChange] = useFilters(game);
  const path = retentionPath(game, state);
  const query = useRead<RetentionResult>(path);
  const facets = useRead<Facets>(facetsPath(game, state)).data;
  const versions = (facets?.app_version ?? []).map((item) => item.value).filter(Boolean).sort((x, y) => y.localeCompare(x, undefined, { numeric: true }));
  return (
    <>
      <Heading title="Retention" />
      <FilterBar game={game} state={state} onChange={onChange} />
      <QueryRegion query={query} path={path} skeleton={<Skeleton kind="stats" />}>
        {(result) => (
          <>
            <div className="kpis three">
              {HEADLINE_DAYS.map((day) => {
                const item = figure(result.aggregate[String(day)], result.context.minimum_players, day);
                return <Metric key={day} label={`Came back day ${day}`} value={item.value} note={item.note} />;
              })}
            </div>
            <section className="panel">
              <div className="panel-header"><h2>By first day</h2></div>
              {result.cohorts.length
                ? <Grid result={result} />
                : <div className="empty-scene"><NightScene /><p>No player started a first session on these days with these filters.</p></div>}
            </section>
          </>
        )}
      </QueryRegion>
      {versions.length > 1 ? <Compare game={game} state={state} versions={versions} /> : null}
    </>
  );
}
