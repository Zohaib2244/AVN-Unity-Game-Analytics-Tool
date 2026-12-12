// History: what changed in this game, newest first, so a move in the numbers can be matched to it.
// Builds come from the events and the editor plugin's release notes, config from published versions,
// and notes are what people add by hand (ad spend, a store feature, an outage).
import { useEffect, useState, type ReactElement } from 'react';
import { Button, Drawer, Segmented, Tag } from '@avn/ui';
import { errorMessage, useRead, write } from '@/api';
import { ConfirmDialog, Empty, Heading, QueryRegion, Skeleton, useNotify } from '@/components/feedback';
import { Field, FormError } from '@/components/forms';
import { Pick } from '@/components/Pick';
import { gameURL } from '@/lib/games';
import type { Game } from '@/lib/types';
import { serverMessage } from './experiments/model';
import { NOTE_KINDS, byDay, byLine, lines, noteMoment, shown, text, title, type Entry, type History, type NoteEntry, type NoteKind, type Shown } from './history/model';

const FILTERS: Array<{ value: Shown; label: string }> = [{ value: 'all', label: 'All' }, { value: 'build', label: 'Builds' }, { value: 'config', label: 'Config' }, { value: 'note', label: 'Notes' }];
const LINES_SHOWN = 4;
const TAGS: Record<Entry['type'], [string, 'info' | 'ok' | 'plain' | 'new']> = { build: ['Build', 'ok'], config: ['Config', 'info'], feature: ['Config', 'info'], note: ['Note', 'plain'] };

export function HistoryPage({ game }: { game: Game }): ReactElement {
  const path = `${gameURL(game)}/history`;
  const query = useRead<History>(path);
  const [filter, setFilter] = useState<Shown>('all');
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState<NoteEntry | null>(null);
  const { toast } = useNotify();
  return (
    <>
      <Heading title="History" />
      <QueryRegion query={query} path={path} skeleton={<Skeleton rows={6} columns={3} />}>{(data) => {
        const days = byDay(shown(data.entries, filter));
        const unnoted = data.entries.some((entry) => entry.type === 'build') && !data.entries.some((entry) => entry.type === 'build' && entry.built_at);
        return (
          <>
            <div className="history-tools">
              <Segmented label="Show" value={filter} onChange={(value) => setFilter(value as Shown)} options={FILTERS} />
              <Button variant="primary" icon="plus" onClick={() => setAdding(true)}>Add note</Button>
            </div>
            {unnoted ? <p className="help">Release notes appear here when the Unity plugin sends them after a build.</p> : null}
            {days.length ? days.map((group) => (
              <section key={group.day} className="panel history-day" aria-label={group.day}>
                <div className="panel-header"><h2>{group.day}</h2></div>
                <ul className="history-list">{group.entries.map((entry, index) => <Row key={index} entry={entry} onRemove={setRemoving} />)}</ul>
              </section>
            )) : <Empty title={data.entries.length ? 'Nothing of this kind' : 'Nothing yet'}>Builds, config changes and notes are listed here.</Empty>}
            {data.more ? <p className="help">{data.more} older entries are not shown.</p> : null}
            {data.small_builds_left_out ? <p className="help">{data.small_builds_left_out === 1 ? '1 build seen by fewer than 3 players is left out.' : `${data.small_builds_left_out} builds seen by fewer than 3 players are left out.`}</p> : null}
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

function Row({ entry, onRemove }: { entry: Entry; onRemove: (note: NoteEntry) => void }): ReactElement {
  const [all, setAll] = useState(false);
  const [word, kind] = TAGS[entry.type];
  const list = lines(entry);
  const body = text(entry);
  return (
    <li className="history-row">
      <span className="history-time">{new Date(entry.at).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}</span>
      <span className="history-kind"><Tag kind={kind}>{entry.type === 'note' ? NOTE_KINDS[entry.kind] ?? word : word}</Tag></span>
      <div className="history-body">
        <p className="history-title"><strong>{title(entry)}</strong><span className="muted">{byLine(entry)}</span></p>
        {body ? <p className="history-text">{body}</p> : null}
        {list.length ? <ul className="history-changes">{(all ? list : list.slice(0, LINES_SHOWN)).map((line, index) => <li key={index}>{line}</li>)}</ul> : null}
        {list.length > LINES_SHOWN ? <button type="button" className="link-button" onClick={() => setAll(!all)}>{all ? 'Show fewer' : `Show all ${list.length}`}</button> : null}
      </div>
      {entry.type === 'note' ? <button type="button" className="link-button history-remove" aria-label={`Delete note: ${entry.title}`} onClick={() => onRemove(entry)}>Delete</button> : <span />}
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
