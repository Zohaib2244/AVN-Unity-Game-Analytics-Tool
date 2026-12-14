// Game info: each version of the game with what changed in it and what happened while it was out, so a
// move in the numbers can be matched to it.
// Builds come from the events and the editor plugin's release notes, config from published versions,
// and notes are what people add by hand (ad spend, a store feature, an outage).
import { useEffect, useState, type ReactElement, type ReactNode } from 'react';
import { Link, useNavigate, useSearch } from '@tanstack/react-router';
import { Button, Tag } from '@avn/ui';
import { Drawer } from '@/components/Drawer';
import { errorMessage, useRead, write } from '@/api';
import { ConfirmDialog, Empty, Heading, QueryRegion, Skeleton, useNotify } from '@/components/feedback';
import { Field, FormError } from '@/components/forms';
import { Chips, Section, Swap } from '@/components/panels';
import { number } from '@/lib/format';
import { gamePath, gameURL } from '@/lib/games';
import type { Game } from '@/lib/types';
import { serverMessage } from './experiments/model';
import { Tabs } from './experiments/parts';
import { About } from './history/About';
import { NextBuild } from './history/NextBuild';
import { NOTE_KINDS, buildEventChanges, byLine, historyTab, lines, noteMoment, releaseAt, releaseName, releases, shortDay, text, title, type Entry, type History, type HistoryTab, type NoteEntry, type NoteKind, type Release } from './history/model';

const TABS: Array<{ key: HistoryTab; title: string }> = [{ key: 'timeline', title: 'Versions' }, { key: 'about', title: 'About' }, { key: 'next', title: 'Next build' }];
const LINES_SHOWN = 4;
const RELEASES_SHOWN = 12;
const BEFORE = 'before';
const TAGS: Record<Entry['type'], [string, 'info' | 'ok' | 'plain']> = { build: ['Build', 'ok'], config: ['Config', 'info'], feature: ['Config', 'info'], note: ['Note', 'plain'], dictionary: ['Events', 'plain'] };

export function HistoryPage({ game }: { game: Game }): ReactElement {
  const { tab: requestedTab, event, v, ...search } = useSearch({ strict: false }) as Record<string, string | undefined>;
  const tab = historyTab(requestedTab);
  const navigate = useNavigate();
  const [adding, setAdding] = useState(false);
  // The moment of a note just added: its version is shown, so the note doesn't seem to vanish.
  const [added, setAdded] = useState<string | null>(null);
  const go = (next: Record<string, string | undefined>) => void navigate({ to: gamePath(game, 'history'), search: next, resetScroll: false });
  const selectTab = (next: HistoryTab) => {
    setAdding(false);
    if (next !== tab) go(next === 'timeline' ? search : { ...search, tab: next });
  };
  return (
    <>
      <Heading title="Game info" actions={tab === 'about' ? null : <Button variant="primary" icon="plus" onClick={() => setAdding(true)}>{tab === 'next' ? 'Add change' : 'Add note'}</Button>} />
      <Tabs label="Views" tabs={TABS} active={tab} onChange={selectTab} />
      <div role="tabpanel" aria-labelledby={`tab-Views-${tab}`} className="xp-tabpanel" tabIndex={0}>
        <Swap id={tab} className="xp-tabpanel">
          {tab === 'about' ? <About key={event} game={game} eventName={event} />
            : tab === 'next' ? <NextBuild game={game} adding={adding} onClose={() => setAdding(false)} />
              : <Versions game={game} chosen={v} added={added} choose={(key) => { setAdded(null); go({ ...search, v: key }); }} />}
        </Swap>
      </div>
      <NoteDrawer game={game} open={adding && tab === 'timeline'} onClose={() => setAdding(false)} onAdded={setAdded} />
    </>
  );
}

/** The versions down one side; the chosen one, with everything that happened while it was out, beside them. */
function Versions({ game, chosen: picked, added, choose }: { game: Game; chosen: string | undefined; added: string | null; choose: (key: string) => void }): ReactElement {
  const path = `${gameURL(game)}/history`;
  const query = useRead<History>(path);
  const [removing, setRemoving] = useState<NoteEntry | null>(null);
  const [older, setOlder] = useState(false);
  const { toast } = useNotify();
  return (
    <>
      <QueryRegion query={query} path={path} skeleton={<Skeleton rows={6} columns={3} />}>{(data) => {
        const grouped = releases(data.entries);
        const chosen = added ? releaseAt(grouped.releases, added) ?? BEFORE : picked;
        const release = grouped.releases.find((item) => item.key === chosen) ?? grouped.releases[0];
        const isBefore = !release || (chosen === BEFORE && grouped.before.length > 0);
        const listed = older ? grouped.releases : grouped.releases.slice(0, RELEASES_SHOWN);
        if (!data.entries.length) return <Empty title="Nothing yet">Versions appear once players open a build. Notes can be added now.</Empty>;
        return (
          <>
            <div className={`releases${grouped.releases.length ? '' : ' alone'}`}>
              {grouped.releases.length ? (
                <nav className="release-rail" aria-label="Versions">
                  {listed.map((item, index) => (
                    <button key={item.key} type="button" className="release-pick" aria-current={!isBefore && item === release ? 'true' : undefined} onClick={() => choose(item.key)}>
                      <span className="release-pick-name mono">{releaseName(item.build)}</span>
                      {index === 0 ? <Tag kind="ok">Latest</Tag> : null}
                      <span className="release-pick-facts">{shortDay(item.build.at)} · {byLine(item.build)}</span>
                    </button>
                  ))}
                  {grouped.releases.length > listed.length ? <button type="button" className="link-button" onClick={() => setOlder(true)}>Show older versions</button> : null}
                  {grouped.before.length ? <button type="button" className="release-pick" aria-current={isBefore ? 'true' : undefined} onClick={() => choose(BEFORE)}><span className="release-pick-name">Before the first version</span></button> : null}
                </nav>
              ) : null}
              <Swap id={isBefore ? BEFORE : release.key} className="release-detail">
                {isBefore
                  ? <Block title={grouped.releases.length ? 'Before the first version' : 'What happened'}><Rows game={game} entries={grouped.before} onRemove={setRemoving} /></Block>
                  : <Detail game={game} release={release} onRemove={setRemoving} />}
              </Swap>
            </div>
            {data.more ? <p className="help"><span className="mono">{number(data.more)}</span> older {data.more === 1 ? 'entry' : 'entries'} left out.</p> : null}
            {data.small_builds_left_out ? <p className="help"><span className="mono">{number(data.small_builds_left_out)}</span> {data.small_builds_left_out === 1 ? 'build' : 'builds'} left out (fewer than <span className="mono">3</span> players).</p> : null}
          </>
        );
      }}</QueryRegion>
      <ConfirmDialog open={!!removing} onClose={() => setRemoving(null)} danger label="Delete note" title="Delete this note?" message={removing?.title ?? ''}
        onConfirm={async () => {
          try { await write(`${path}/notes/${removing!.id}`, { method: 'DELETE' }); }
          catch (caught) { throw new Error(serverMessage(errorMessage(caught))); }
          toast('Note deleted.');
        }} />
    </>
  );
}

function Block({ title: heading, children }: { title: string; children: ReactNode }): ReactElement {
  return (
    <section className="panel release-block" aria-label={heading}>
      <div className="panel-header"><h2>{heading}</h2></div>
      {children}
    </section>
  );
}

function Detail({ game, release, onRemove }: { game: Game; release: Release; onRemove: (note: NoteEntry) => void }): ReactElement {
  const { build } = release;
  const changes = buildEventChanges(build);
  return (
    <>
      <header className="release-head">
        <h2>Version <span className="mono">{releaseName(build)}</span></h2>
        <p>{byLine(build)} · from {shortDay(build.at)}{release.until ? ` to ${shortDay(release.until)}` : ', still the latest'}</p>
      </header>
      <Block title="What changed in it">
        <div className="release-build">
          {build.notes ? <p className="history-text">{build.notes}</p> : null}
          <Lines list={build.changes} />
          {changes.map(({ label, names }) => <p className="history-event-changes" key={label}><span className="muted">{label}</span> <EventLinks game={game} names={names} /></p>)}
          {!build.notes && !build.changes.length && !changes.length ? <p className="muted">This build sent no release notes.</p> : null}
        </div>
      </Block>
      {release.findings.length ? <Block title="Findings and decisions"><Rows game={game} entries={release.findings} onRemove={onRemove} /></Block> : null}
      {release.others.length ? <Block title="Also while it was out"><Rows game={game} entries={release.others} onRemove={onRemove} /></Block> : null}
    </>
  );
}

function Lines({ list }: { list: string[] }): ReactElement | null {
  const [all, setAll] = useState(false);
  if (!list.length) return null;
  return (
    <>
      <ul className="history-changes">{(all ? list : list.slice(0, LINES_SHOWN)).map((line, index) => <li key={index}>{line}</li>)}</ul>
      {list.length > LINES_SHOWN ? <button type="button" className="link-button" onClick={() => setAll(!all)}>{all ? 'Show fewer' : <>Show all <span className="mono">{number(list.length)}</span></>}</button> : null}
    </>
  );
}

function EventLinks({ game, names, dictionary = false }: { game: Game; names: string[]; dictionary?: boolean }): ReactElement {
  const to = gamePath(game, dictionary ? 'dictionary' : 'history');
  return <>{names.map((name, index) => (
    <span key={name}><Link className="text-link mono" to={to} search={dictionary ? { event: name } : { tab: 'about', event: name }}>{name}</Link>{index < names.length - 1 ? ', ' : ''}</span>
  ))}</>;
}

function Rows({ game, entries, onRemove }: { game: Game; entries: Entry[]; onRemove: (note: NoteEntry) => void }): ReactElement {
  return <ul className="history-list">{entries.map((entry) => <Row key={JSON.stringify(entry)} game={game} entry={entry} onRemove={onRemove} />)}</ul>;
}

function Row({ game, entry, onRemove }: { game: Game; entry: Entry; onRemove: (note: NoteEntry) => void }): ReactElement {
  const [word, kind] = TAGS[entry.type];
  const body = text(entry);
  const dictionary = entry.type === 'dictionary' ? entry : null;
  return (
    <li className="history-row">
      <time className="history-time" dateTime={entry.at} title={new Date(entry.at).toLocaleString()}>{new Date(entry.at).toLocaleDateString(undefined, { day: 'numeric', month: 'short' })}</time>
      <span className="history-kind"><Tag kind={kind}>{entry.type === 'note' ? NOTE_KINDS[entry.kind] ?? word : word}</Tag></span>
      <div className="history-body">
        <p className="history-title">
          <span>
            <strong>{title(entry)}</strong>
            {dictionary?.names.length ? <>: <EventLinks game={game} names={dictionary.names} dictionary /></> : null}
            {dictionary?.more ? <>{dictionary.names.length ? ' and ' : ': '}<span className="mono">{number(dictionary.more)}</span> more</> : null}
          </span>
          <span className="muted">{byLine(entry)}</span>
        </p>
        {body ? <p className="history-text">{body}</p> : null}
        <Lines list={lines(entry)} />
      </div>
      {entry.type === 'note' ? <button type="button" className="link-button history-remove" aria-label={`Delete note: ${entry.title}`} onClick={() => onRemove(entry)}>Delete</button> : null}
    </li>
  );
}

function today(): string {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
}

const KIND_OPTIONS = (Object.keys(NOTE_KINDS) as NoteKind[]).map((value) => ({ value, label: NOTE_KINDS[value] }));

function NoteDrawer({ game, open, onClose, onAdded }: { game: Game; open: boolean; onClose: () => void; onAdded: (at: string) => void }): ReactElement {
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
      const at = noteMoment(day);
      await write(`${gameURL(game)}/history/notes`, { method: 'POST', body: JSON.stringify({ at, kind, title: name.trim(), details }) });
      onAdded(at); toast('Note added.'); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <Drawer open={open} onClose={() => { if (!busy) onClose(); }} title="Add note"
      footer={<div className="xp-drawer-foot">
        {error ? <FormError error={error} /> : null}
        <div className="xp-drawer-actions"><Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Save note</Button></div>
      </div>}>
      <form className="panel-form" onSubmit={(event) => event.preventDefault()}>
        <Section title="What happened" need="required">
          <input id="note-title" aria-label="What happened" maxLength={120} value={name} placeholder="Started a US ad campaign" onChange={(event) => { setName(event.target.value); setError(''); }} />
          <Field label="Day" htmlFor="note-day"><input id="note-day" type="date" value={day} max={today()} onChange={(event) => setDay(event.target.value)} /></Field>
          <Field label="Kind"><Chips<NoteKind> single label="Kind" options={KIND_OPTIONS} selected={[kind]} onChange={([next]) => { if (next) setKind(next); }} /></Field>
        </Section>
        <Section title="Details" need="optional">
          <textarea id="note-details" aria-label="Details" maxLength={2000} value={details} onChange={(event) => setDetails(event.target.value)} />
        </Section>
      </form>
    </Drawer>
  );
}
