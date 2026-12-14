// History: what changed in this game, newest first, so a move in the numbers can be matched to it.
// Builds come from the events and the editor plugin's release notes, config from published versions,
// and notes are what people add by hand (ad spend, a store feature, an outage).
import { useEffect, useState, type ReactElement } from 'react';
import { Link, useNavigate, useSearch } from '@tanstack/react-router';
import { Button, Drawer, Segmented, Tag } from '@avn/ui';
import { errorMessage, useRead, write } from '@/api';
import { ConfirmDialog, Empty, Heading, QueryRegion, Skeleton, useNotify } from '@/components/feedback';
import { Field, FormError } from '@/components/forms';
import { Pick } from '@/components/Pick';
import { number } from '@/lib/format';
import { gamePath, gameURL } from '@/lib/games';
import type { Game } from '@/lib/types';
import { serverMessage } from './experiments/model';
import { Tabs } from './experiments/parts';
import { About } from './history/About';
import { NextBuild } from './history/NextBuild';
import { NOTE_KINDS, buildEventChanges, byDay, byLine, historyTab, lines, noteMoment, shown, text, title, type Entry, type History, type HistoryTab, type NoteEntry, type NoteKind, type Shown } from './history/model';

const TABS: Array<{ key: HistoryTab; title: string }> = [{ key: 'timeline', title: 'Timeline' }, { key: 'about', title: 'About' }, { key: 'next', title: 'Next build' }];
const FILTERS: Array<{ value: Shown; label: string }> = [{ value: 'all', label: 'All' }, { value: 'build', label: 'Builds' }, { value: 'config', label: 'Config' }, { value: 'event', label: 'Events' }, { value: 'note', label: 'Notes' }];
const LINES_SHOWN = 4;
const TAGS: Record<Entry['type'], [string, 'info' | 'ok' | 'plain']> = { build: ['Build', 'ok'], config: ['Config', 'info'], feature: ['Config', 'info'], note: ['Note', 'plain'], dictionary: ['Events', 'plain'] };

export function HistoryPage({ game }: { game: Game }): ReactElement {
  const { tab: requestedTab, event, ...search } = useSearch({ strict: false });
  const tab = historyTab(requestedTab);
  const navigate = useNavigate();
  const [filter, setFilter] = useState<Shown>('all');
  const selectTab = (next: HistoryTab) => {
    if (next !== tab) void navigate({ to: gamePath(game, 'history'), search: next === 'timeline' ? search : { ...search, tab: next }, resetScroll: false });
  };
  return (
    <>
      <Heading title="Game info" />
      <Tabs label="Views" tabs={TABS} active={tab} onChange={selectTab} />
      <div role="tabpanel" aria-labelledby={`tab-Views-${tab}`} className="xp-tabpanel" tabIndex={0}>
        {tab === 'about' ? <About key={event} game={game} eventName={event} />
          : tab === 'next' ? <NextBuild game={game} />
            : <Timeline game={game} filter={filter} setFilter={setFilter} />}
      </div>
    </>
  );
}

function Timeline({ game, filter, setFilter }: { game: Game; filter: Shown; setFilter: (value: Shown) => void }): ReactElement {
  const path = `${gameURL(game)}/history`;
  const query = useRead<History>(path);
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState<NoteEntry | null>(null);
  const { toast } = useNotify();
  return (
    <>
      <QueryRegion query={query} path={path} skeleton={<Skeleton rows={6} columns={3} />}>{(data) => {
        const days = byDay(shown(data.entries, filter));
        return (
          <>
            <div className="history-tools">
              <Segmented label="Show" value={filter} onChange={(value) => setFilter(value as Shown)} options={FILTERS} />
              <Button variant="primary" icon="plus" onClick={() => setAdding(true)}>Add note</Button>
            </div>
            {days.length ? days.map((group) => (
              <section key={group.day} className="panel history-day" aria-label={group.day}>
                <div className="panel-header"><h2>{group.day}</h2></div>
                <ul className="history-list">{group.entries.map((entry) => <Row key={JSON.stringify(entry)} game={game} entry={entry} onRemove={setRemoving} />)}</ul>
              </section>
            )) : <Empty title={data.entries.length ? 'Nothing of this kind' : 'Nothing yet'} />}
            {data.more ? <p className="help"><span className="mono">{number(data.more)}</span> older {data.more === 1 ? 'entry' : 'entries'} left out.</p> : null}
            {data.small_builds_left_out ? <p className="help"><span className="mono">{number(data.small_builds_left_out)}</span> {data.small_builds_left_out === 1 ? 'build' : 'builds'} left out (fewer than <span className="mono">3</span> players).</p> : null}
          </>
        );
      }}</QueryRegion>
      <NoteDrawer game={game} open={adding} onClose={() => setAdding(false)} />
      <ConfirmDialog open={!!removing} onClose={() => setRemoving(null)} danger label="Delete note" title="Delete this note?" message={removing?.title ?? ''}
        onConfirm={async () => {
          try { await write(`${path}/notes/${removing!.id}`, { method: 'DELETE' }); }
          catch (caught) { throw new Error(serverMessage(errorMessage(caught))); }
          toast('Note deleted.');
        }} />
    </>
  );
}

function EventLinks({ game, names, dictionary = false }: { game: Game; names: string[]; dictionary?: boolean }): ReactElement {
  const to = gamePath(game, dictionary ? 'dictionary' : 'history');
  return <>{names.map((name, index) => (
    <span key={name}><Link className="text-link mono" to={to} search={dictionary ? { event: name } : { tab: 'about', event: name }}>{name}</Link>{index < names.length - 1 ? ', ' : ''}</span>
  ))}</>;
}

function Row({ game, entry, onRemove }: { game: Game; entry: Entry; onRemove: (note: NoteEntry) => void }): ReactElement {
  const [all, setAll] = useState(false);
  const [word, kind] = TAGS[entry.type];
  const list = lines(entry);
  const body = text(entry);
  const dictionary = entry.type === 'dictionary' ? entry : null;
  return (
    <li className="history-row">
      <time className="history-time mono" dateTime={entry.at}>{new Date(entry.at).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}</time>
      <span className="history-kind"><Tag kind={kind}>{entry.type === 'note' ? NOTE_KINDS[entry.kind] ?? word : word}</Tag></span>
      <div className="history-body">
        <p className="history-title">
          <span>
            <strong>{entry.type === 'build' ? <>Version <span className="mono">{entry.app_version}{entry.build ? ` (${entry.build})` : ''}</span></> : title(entry)}</strong>
            {dictionary?.names.length ? <>: <EventLinks game={game} names={dictionary.names} dictionary /></> : null}
            {dictionary?.more ? <>{dictionary.names.length ? ' and ' : ': '}<span className="mono">{number(dictionary.more)}</span> more</> : null}
          </span>
          <span className="muted">{entry.type === 'build' && entry.players ? <><span className="mono">{number(entry.players)}</span> {entry.players === 1 ? 'player' : 'players'}</> : byLine(entry)}</span>
        </p>
        {entry.type === 'build' ? buildEventChanges(entry).map(({ label, names }) => (
          <p className="history-event-changes" key={label}><span className="muted">{label}</span> <EventLinks game={game} names={names} /></p>
        )) : null}
        {body ? <p className="history-text">{body}</p> : null}
        {list.length ? <ul className="history-changes">{(all ? list : list.slice(0, LINES_SHOWN)).map((line, index) => <li key={index}>{line}</li>)}</ul> : null}
        {list.length > LINES_SHOWN ? <button type="button" className="link-button" onClick={() => setAll(!all)}>{all ? 'Show fewer' : <>Show all <span className="mono">{number(list.length)}</span></>}</button> : null}
      </div>
      {entry.type === 'note' ? <button type="button" className="link-button history-remove" aria-label={`Delete note: ${entry.title}`} onClick={() => onRemove(entry)}>Delete</button> : null}
    </li>
  );
}

function today(): string {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
}

function NoteDrawer({ game, open, onClose }: { game: Game; open: boolean; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [day, setDay] = useState(today);
  const [kind, setKind] = useState<NoteKind>('other');
  const [name, setName] = useState('');
  const [details, setDetails] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  useEffect(() => { if (open) { setDay(today()); setKind('other'); setName(''); setDetails(''); setError(''); } }, [open]);
  const save = async () => {
    if (!name.trim()) { setError('Say what happened.'); return; }
    if (!day) { setError('Choose a day.'); return; }
    setBusy(true); setError('');
    try {
      await write(`${gameURL(game)}/history/notes`, { method: 'POST', body: JSON.stringify({ at: noteMoment(day), kind, title: name.trim(), details }) });
      toast('Note added.'); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <Drawer open={open} onClose={() => { if (!busy) onClose(); }} title="Add note"
      footer={<div className="xp-drawer-actions"><Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Save note</Button></div>}>
      <form className="xp-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
        <Field label="What happened" htmlFor="note-title"><input id="note-title" maxLength={120} value={name} placeholder="Started a US ad campaign" onChange={(event) => setName(event.target.value)} /></Field>
        <div className="xp-pair">
          <Field label="Day" htmlFor="note-day"><input id="note-day" type="date" value={day} max={today()} onChange={(event) => setDay(event.target.value)} /></Field>
          <Field label="Kind"><Pick<NoteKind> plain label="Kind" field="kind" value={kind} options={(Object.keys(NOTE_KINDS) as NoteKind[]).map((value) => ({ value, label: NOTE_KINDS[value] }))} onChange={setKind} /></Field>
        </div>
        <Field label="Details" htmlFor="note-details"><textarea id="note-details" maxLength={2000} value={details} onChange={(event) => setDetails(event.target.value)} /></Field>
        {error ? <FormError error={error} /> : null}
        <button type="submit" hidden />
      </form>
    </Drawer>
  );
}
