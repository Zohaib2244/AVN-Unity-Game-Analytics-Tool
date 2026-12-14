// The changes lined up for the next build of a game: added by people here or by their agents,
// and kept until someone marks them done or dropped.
import { useEffect, useState, type ReactElement } from 'react';
import { Button, Tag } from '@avn/ui';
import { Drawer } from '@/components/Drawer';
import { errorMessage, useRead, write } from '@/api';
import { Empty, QueryRegion, Skeleton, useNotify } from '@/components/feedback';
import { FormError } from '@/components/forms';
import { Section } from '@/components/panels';
import { displayDate, number } from '@/lib/format';
import { gameURL } from '@/lib/games';
import type { Game } from '@/lib/types';
import { serverMessage } from '../experiments/model';

export type NextItem = { id: string; title: string; why: string; status: 'open' | 'done' | 'dropped'; version: string; actor: string; created_at: string; updated_at: string };
export type NextList = { open: NextItem[]; closed: NextItem[]; more_closed: number };

export function NextBuild({ game, adding, onClose }: { game: Game; adding: boolean; onClose: () => void }): ReactElement {
  const path = `${gameURL(game)}/next-build`;
  const query = useRead<NextList>(path);
  const { toast, toastError } = useNotify();
  const set = async (item: NextItem, status: NextItem['status']): Promise<boolean> => {
    try {
      await write(`${path}/${item.id}`, { method: 'PATCH', body: JSON.stringify({ status }) });
      return true;
    } catch (caught) { toastError(caught); return false; }
  };
  const close = async (item: NextItem, status: 'done' | 'dropped') => {
    if (await set(item, status)) toast(status === 'done' ? 'Marked done.' : 'Dropped.', { label: 'Undo', run: () => void set(item, 'open') });
  };
  return (
    <>
      <QueryRegion query={query} path={path} skeleton={<Skeleton rows={4} columns={2} />}>{(data) => (
        <>
          {data.open.length ? (
            <section className="panel" aria-labelledby="next-waiting">
              <div className="panel-header"><h2 id="next-waiting">Waiting <span className="count">{number(data.open.length)}</span></h2></div>
              <ul className="next-list">
                {data.open.map((item) => (
                  <Row key={item.id} item={item}>
                    <Button onClick={() => void close(item, 'done')} aria-label={`Done: ${item.title}`}>Done</Button>
                    <button type="button" className="link-button" onClick={() => void close(item, 'dropped')} aria-label={`Drop: ${item.title}`}>Drop</button>
                  </Row>
                ))}
              </ul>
            </section>
          ) : <Empty title="Nothing waiting">Changes you or your agent line up appear here.</Empty>}
          {data.closed.length ? (
            <section className="panel" aria-labelledby="next-finished">
              <div className="panel-header"><h2 id="next-finished">Finished</h2></div>
              <ul className="next-list">
                {data.closed.map((item) => (
                  <Row key={item.id} item={item}>
                    <button type="button" className="link-button" onClick={() => void set(item, 'open')} aria-label={`Reopen: ${item.title}`}>Reopen</button>
                  </Row>
                ))}
              </ul>
            </section>
          ) : null}
          {data.more_closed ? <p className="help"><span className="mono">{number(data.more_closed)}</span> older finished left out.</p> : null}
        </>
      )}</QueryRegion>
      <AddDrawer path={path} open={adding} onClose={onClose} />
    </>
  );
}

function Row({ item, children }: { item: NextItem; children: ReactElement | ReactElement[] }): ReactElement {
  return (
    <li className="next-row">
      <div className="next-body">
        <p className="next-title">
          <strong>{item.title}</strong>
          {item.status !== 'open' ? <Tag kind={item.status === 'done' ? 'ok' : 'plain'}>{item.status === 'done' ? 'Done' : 'Dropped'}</Tag> : null}
          {item.version ? <span className="mono muted">{item.version}</span> : null}
        </p>
        {item.why ? <p className="next-why">{item.why}</p> : null}
        <p className="small muted">{item.actor}, {displayDate(item.created_at)}</p>
      </div>
      <div className="next-actions">{children}</div>
    </li>
  );
}

function AddDrawer({ path, open, onClose }: { path: string; open: boolean; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [name, setName] = useState('');
  const [why, setWhy] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  useEffect(() => { if (open) { setName(''); setWhy(''); setError(''); } }, [open]);
  const save = async () => {
    if (!name.trim()) { setError('Say what to change.'); return; }
    setBusy(true); setError('');
    try {
      await write(path, { method: 'POST', body: JSON.stringify({ title: name.trim(), why }) });
      toast('Change added.'); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <Drawer open={open} onClose={() => { if (!busy) onClose(); }} title="Add change"
      footer={<div className="xp-drawer-foot">
        {error ? <FormError error={error} /> : null}
        <div className="xp-drawer-actions"><Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Save change</Button></div>
      </div>}>
      <form className="panel-form" onSubmit={(event) => event.preventDefault()}>
        <Section title="What to change" need="required">
          <input id="next-title" aria-label="What to change" maxLength={160} value={name} placeholder="Make level 9 easier" onChange={(event) => { setName(event.target.value); setError(''); }} />
        </Section>
        <Section title="Why" need="optional">
          <textarea id="next-why" aria-label="Why" maxLength={2000} value={why} onChange={(event) => setWhy(event.target.value)} />
        </Section>
      </form>
    </Drawer>
  );
}
