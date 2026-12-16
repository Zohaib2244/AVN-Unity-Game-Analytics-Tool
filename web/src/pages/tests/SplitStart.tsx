// Starting a test while others already use its players. A player is only ever in one test, so the running
// tests and this one share 100% of players: the dialog shows each test's part now and after, and the days
// it still needs (experiments.py `room`). The server refuses a split that is no longer the one shown.
import { useEffect, useState, type ReactElement } from 'react';
import { Button } from '@avn/ui';
import { errorMessage } from '@/api';
import { number } from '@/lib/format';
import { DialogShell } from '@/components/feedback';
import { FormError } from '@/components/forms';
import { serverMessage } from '../experiments/model';
import type { Room } from '../experiments/types';

export const sameVariable = (name: string | null | undefined): string => `${name} changes the same variable and isn’t decided yet. Shipping it would change this test’s values.`;

const daysText = (days: number | null): string => (days === null ? '—' : number(days));

export function SplitStart({ room, starting, open, onClose, onQueue, onStart }: { room: Room; starting: string; open: boolean; onClose: () => void; onQueue?: () => Promise<void>; onStart: (split: Record<string, number>) => Promise<void> }): ReactElement {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { if (!open) { setBusy(false); setError(''); } }, [open]);
  const run = async (work: () => Promise<void>) => {
    setBusy(true); setError('');
    try { await work(); onClose(); }
    catch (caught) { setError(serverMessage(errorMessage(caught))); setBusy(false); }
  };
  const known = room.tests.some((test) => test.split_days !== null);
  const late = room.tests.filter((test) => test.split_days !== null && test.split_days > test.max_days);
  return (
    <DialogShell open={open} onOpenChange={(next) => { if (!next && !busy) onClose(); }} title="Split players between tests?">
      <p>A player is only in one test at a time.</p>
      <div className="table-wrap"><table className="xp-table xp-split">
        <thead>
          <tr><th rowSpan={2}>Test</th><th colSpan={2} className="xp-split-group">Players</th>{known ? <th colSpan={2} className="xp-split-group" title="Days until the test has enough players, if it finds a 10% change">Days left</th> : null}</tr>
          <tr><th className="num">Now</th><th className="num">After</th>{known ? <><th className="num">Now</th><th className="num">After</th></> : null}</tr>
        </thead>
        <tbody>{room.tests.map((test) => (
          <tr key={test.id}>
            <th scope="row">{test.name}</th>
            <td className="num">{test.id === starting ? '—' : `${test.share_percent}%`}</td>
            <td className="num"><b>{test.split_percent}%</b></td>
            {known ? <><td className="num">{test.id === starting ? '—' : daysText(test.days)}</td><td className="num"><b>{daysText(test.split_days)}</b></td></> : null}
          </tr>
        ))}</tbody>
      </table></div>
      {known ? null : <p className="muted small">Too few players yet to estimate the days.</p>}
      {late.map((test) => <p key={test.id} className="xp-warning" role="alert">{test.name} stops after {test.max_days} days, before it has enough players.</p>)}
      {room.same_variable ? <p className="xp-warning" role="alert">{sameVariable(room.same_variable)}</p> : null}
      {error ? <FormError error={error} /> : null}
      <div className="modal-actions"><Button onClick={onClose} disabled={busy}>Cancel</Button>{onQueue ? <Button disabled={busy} onClick={() => void run(onQueue)}>Queue it instead</Button> : null}<Button variant="primary" loading={busy} loadingLabel="Starting…" onClick={() => void run(() => onStart(Object.fromEntries(room.tests.map((test) => [test.id, test.split_percent]))))}>Split and start</Button></div>
    </DialogShell>
  );
}
