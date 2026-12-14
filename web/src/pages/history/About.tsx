import { Fragment, useLayoutEffect, useMemo, useRef, useState, type ReactElement } from 'react';
import { Link } from '@tanstack/react-router';
import { useWindowVirtualizer } from '@tanstack/react-virtual';
import { Tag } from '@avn/ui';
import { useRead } from '@/api';
import { Empty, QueryRegion, Skeleton } from '@/components/feedback';
import { Ico } from '@/components/icons';
import { displayDate, number } from '@/lib/format';
import { gamePath, gameURL } from '@/lib/games';
import type { Game } from '@/lib/types';
import { typeLabel, valueText } from '../experiments/model';
import { eventPlayerSearch, searchEvents, type AboutConfig, type AboutData, type AboutEvent } from './aboutModel';

export function About({ game, eventName }: { game: Game; eventName?: string }): ReactElement {
  const path = `${gameURL(game)}/about`;
  const query = useRead<AboutData>(path);
  return (
    <QueryRegion query={query} path={path} skeleton={<><Skeleton kind="stats" /><Skeleton rows={6} columns={5} /></>}>
      {(data) => (
        <>
          <Summary data={data} />
          {data.config.on ? <ConfigValues game={game} config={data.config} /> : null}
          <Events game={game} events={data.events} more={data.more_events} eventName={eventName} />
        </>
      )}
    </QueryRegion>
  );
}

function Summary({ data }: { data: AboutData }): ReactElement {
  const { current, first_event_at: first, last_event_at: last } = data;
  const facts = [
    ['Current version', current?.app_version],
    ['Build', current?.build],
    ['SDK version', current?.sdk_version],
    ['Plugin version', current?.plugin_version],
    ...(first === last
      ? [['Data received', first ? displayDate(first) : null]]
      : [['First data', first ? displayDate(first) : null], ['Last data', last ? displayDate(last) : null]]),
  ];
  return (
    <dl className="panel game-info-facts" aria-label="Game summary">
      {facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd className="mono">{value || '—'}</dd></div>)}
    </dl>
  );
}

function ConfigValues({ game, config }: { game: Game; config: Extract<AboutConfig, { on: true }> }): ReactElement {
  const hasOverrides = config.values.some((value) => value.overrides > 0);
  return (
    <section className="panel game-info-config" aria-labelledby="game-info-config-heading">
      <div className="panel-header">
        <div className="game-info-config-status">
          <h2 id="game-info-config-heading">Remote Config</h2>
          {config.version !== null ? <span className="small muted">Version <span className="mono">{number(config.version)}</span></span> : null}
          {config.paused ? <Tag kind="bad">Paused</Tag> : null}
        </div>
        <Link className="text-link" to={gamePath(game, 'config')}>Open Config</Link>
      </div>
      {config.values.length ? (
        <table className="xp-table xp-stack game-info-table game-info-values" aria-labelledby="game-info-config-heading">
          <thead><tr><th scope="col">Key</th><th scope="col">Default</th><th scope="col">Type</th><th scope="col">Applies</th>{hasOverrides ? <th scope="col" className="num">Overrides</th> : null}</tr></thead>
          <tbody>
            {config.values.map((value) => (
              <tr key={value.key}>
                <th scope="row"><code><Name text={value.key} /></code>{value.description ? <div className="small muted">{value.description}</div> : null}</th>
                <td data-label="Default"><code>{valueText(value.default)}</code></td>
                <td data-label="Type"><span>{typeLabel({ type: value.type, allowed: value.allowed ?? null })}</span></td>
                <td data-label="Applies"><span>{value.live ? 'Live' : 'At launch'}</span></td>
                {hasOverrides ? <td className="num" data-label="Overrides"><span>{number(value.overrides)}</span></td> : null}
              </tr>
            ))}
          </tbody>
        </table>
      ) : <div className="panel-body muted">No config values yet</div>}
    </section>
  );
}

type EventRows = { game: Game; events: AboutEvent[]; open: string | undefined; onToggle: (name: string) => void };

function Events({ game, events, more, eventName }: { game: Game; events: AboutEvent[]; more: number; eventName?: string }): ReactElement {
  const [search, setSearch] = useState(eventName ?? '');
  const [exactName, setExactName] = useState(eventName);
  const [open, setOpen] = useState(eventName);
  const matches = useMemo(() => searchEvents(events, search, exactName), [events, search, exactName]);
  const section = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    if (eventName === undefined) return;
    const frame = requestAnimationFrame(() => {
      section.current?.scrollIntoView?.({ block: 'start' });
      section.current?.querySelector<HTMLElement>('button[aria-expanded="true"], .empty a')?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [eventName]);
  const noMatch = (events.length > 0 || !!eventName) && (search.trim() !== '' || exactName !== undefined);
  const onToggle = (name: string) => setOpen((previous) => previous === name ? undefined : name);
  return (
    <section ref={section} className="panel game-info-events" aria-labelledby="game-info-events-heading">
      <div className="panel-header">
        <h2 id="game-info-events-heading">Events</h2>
        <div className="search">
          <Ico name="search" size={16} />
          <input type="search" aria-label="Search events" placeholder="Search events" value={search} onChange={(event) => { setSearch(event.target.value); setExactName(undefined); }} />
        </div>
      </div>
      {matches.length ? (
        <table className="xp-table xp-stack game-info-table game-info-event-table" aria-labelledby="game-info-events-heading">
          <thead><tr><th scope="col">Name</th><th scope="col">What it means</th><th scope="col" className="num">Players</th><th scope="col" className="num">First version</th><th scope="col" className="num">Last version</th></tr></thead>
          {matches.length > 200
            ? <VirtualEventRows game={game} events={matches} open={open} onToggle={onToggle} />
            : matches.map((item) => <EventRow key={item.name} game={game} item={item} open={open === item.name} onToggle={onToggle} />)}
        </table>
      ) : (
        <Empty title={noMatch ? 'No events match' : 'No events yet'} action={exactName !== undefined
          ? <DictionaryLink game={game} name={exactName} />
          : undefined}>{noMatch && exactName === undefined ? 'Try another name or description.' : null}</Empty>
      )}
      {more > 0 ? (
        <div className="game-info-more small muted">
          <span><span className="mono">{number(more)}</span> more {more === 1 ? 'event' : 'events'}</span>
          <DictionaryLink game={game} />
        </div>
      ) : null}
    </section>
  );
}

function VirtualEventRows({ game, events, open, onToggle }: EventRows): ReactElement {
  const start = useRef<HTMLTableSectionElement>(null);
  const [margin, setMargin] = useState(0);
  useLayoutEffect(() => {
    const marker = start.current;
    if (!marker) return;
    const update = () => setMargin(marker.getBoundingClientRect().top + window.scrollY);
    update();
    const observer = new ResizeObserver(update);
    const panel = marker.closest('.query-region');
    if (panel) observer.observe(panel);
    window.addEventListener('resize', update);
    return () => { observer.disconnect(); window.removeEventListener('resize', update); };
  }, []);
  const virtual = useWindowVirtualizer({
    count: events.length, estimateSize: () => 66, overscan: 8, scrollMargin: margin,
    getItemKey: (index) => events[index]!.name,
  });
  const rows = virtual.getVirtualItems();
  const before = rows.length ? rows[0]!.start - margin : 0;
  const after = rows.length ? virtual.getTotalSize() + margin - rows[rows.length - 1]!.end : virtual.getTotalSize();
  return (
    <>
      <tbody ref={start} aria-hidden="true" className="game-info-spacer"><tr><td colSpan={5} style={{ height: before }} /></tr></tbody>
      {rows.map((row) => {
        const item = events[row.index]!;
        return <EventRow key={row.key} game={game} item={item} open={open === item.name} onToggle={onToggle} index={row.index} measure={virtual.measureElement} />;
      })}
      {after > 0 ? <tbody aria-hidden="true" className="game-info-spacer"><tr><td colSpan={5} style={{ height: after }} /></tr></tbody> : null}
    </>
  );
}

function DictionaryLink({ game, name }: { game: Game; name?: string }): ReactElement {
  return <Link className="text-link" to={gamePath(game, 'dictionary')} search={name === undefined ? undefined : { event: name }}>Event dictionary</Link>;
}

function EventRow({ game, item, open, onToggle, index, measure }: {
  game: Game; item: AboutEvent; open: boolean; onToggle: (name: string) => void;
  index?: number; measure?: (element: HTMLTableSectionElement | null) => void;
}): ReactElement {
  const playerSearch = useMemo(() => eventPlayerSearch(item), [item]);
  return (
    <tbody ref={measure} data-index={index} className="game-info-event">
      <tr>
        <th scope="row">
          <button type="button" className="game-info-event-toggle" aria-label={item.name} aria-expanded={open} onClick={() => onToggle(item.name)}>
            <Ico name="chevron" size={14} /><code><Name text={item.name} /></code>
          </button>
          {item.count === 0 ? <div className="small muted game-info-event-status">Never received</div> : null}
        </th>
        <td data-label="What it means">
          {item.description.trim() ? <span>{item.description}</span> : <span className="muted">No description <span aria-hidden="true">·</span> <DictionaryLink game={game} name={item.name} /></span>}
        </td>
        <td className="num" data-label="Players">
          {playerSearch ? <Link className="text-link" to={gamePath(game, 'players')} search={playerSearch} aria-label={`See ${number(item.players)} players for ${item.name}`}>{number(item.players)}</Link>
            : <span>{item.count ? number(item.players) : '—'}</span>}
        </td>
        <td className="num" data-label="First version"><span>{item.first_version || '—'}</span></td>
        <td className="num" data-label="Last version"><span>{item.last_version || '—'}</span></td>
      </tr>
      {open ? <tr className="game-info-event-detail"><td colSpan={5}><Parameters params={item.params} /></td></tr> : null}
    </tbody>
  );
}

/** A long name wraps after an underscore, not in the middle of a word. */
function Name({ text }: { text: string }): ReactElement {
  return <>{text.split('_').map((part, index) => <Fragment key={index}>{index ? <>_<wbr /></> : null}{part}</Fragment>)}</>;
}

/** Two are enough to show the shape of long values (IDs, hashes); more only bury the next parameter. */
function samples<T>(values: T[]): T[] {
  return values.some((value) => String(value).length > 24) ? values.slice(0, 2) : values;
}

function Parameters({ params }: { params: AboutEvent['params'] }): ReactElement {
  if (!params.length) return <div className="small muted">No parameters</div>;
  return (
    <table className="xp-table xp-stack game-info-table game-info-params" aria-label="Parameters">
      <thead><tr><th scope="col">Parameter</th><th scope="col">What it means</th><th scope="col">Sample values</th></tr></thead>
      <tbody>
        {params.map((param) => (
          <tr key={param.key}>
            <th scope="row"><code><Name text={param.key} /></code></th>
            <td data-label="What it means"><span>{param.description || '—'}</span></td>
            <td data-label="Sample values">
              {param.values.length
                ? <ul className="game-info-samples">{samples(param.values).map((value, index) => <li key={index}><code>{valueText(value)}</code></li>)}</ul>
                : <span>—</span>}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
