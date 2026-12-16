// The test queue on Tests: drafts that start by themselves, one after another, as running tests finish
// (experiment_queue.py). A lead orders it, sets how many tests run at once, and pauses it.
import { useEffect, useRef, useState, type ReactElement } from 'react';
import { Link } from '@tanstack/react-router';
import { Button, Tag } from '@avn/ui';
import { errorMessage, useRead, write } from '@/api';
import { gamePath } from '@/lib/games';
import type { Game } from '@/lib/types';
import { useNotify } from '@/components/feedback';
import { metricLabel } from '../experiments/model';
import { configPath, testsPath, useRoles } from '../experiments/parts';
import type { Experiment, Queue, QueuePlan } from '../experiments/types';
import { startsWords, takesWords } from './model';

const CHOICES = [1, 2, 3, 4, 5];

/** Add a draft to the end of the queue, or take one out with an Undo that puts it back in its place. */
export function useQueue(game: Game): { add: (id: string) => Promise<Queue>; remove: (id: string, name: string, index: number) => Promise<void>; order: (ids: string[]) => Promise<void> } {
  const { toast, toastError } = useNotify();
  const path = testsPath(game);
  const order = async (ids: string[]) => { await write(`${path}/queue`, { method: 'PUT', body: JSON.stringify({ ids }) }); };
  return {
    order,
    add: async (id) => {
      const queue = await write<Queue>(`${path}/${encodeURIComponent(id)}/queue`, { method: 'POST' });
      toast(`Added to the queue, number ${queue.items.findIndex((item) => item.id === id) + 1}.`);
      return queue;
    },
    remove: async (id, name, index) => {
      await write(`${path}/${encodeURIComponent(id)}/queue`, { method: 'DELETE' });
      const undo = async () => {
        // Back to its old place among the tests that wait now, whatever else changed since.
        const ids = (await write<Queue>(`${path}/${encodeURIComponent(id)}/queue`, { method: 'POST' })).items.map((item) => item.id).filter((item) => item !== id);
        if (index < ids.length) { ids.splice(index, 0, id); await order(ids); }
      };
      toast(`${name} left the queue. It is a draft again.`, { label: 'Undo', run: () => { void undo().catch((error: unknown) => { if (!/already in the queue/.test(errorMessage(error))) toastError(error); }); } });
    },
  };
}

export function QueuePanel({ game, queue, tests }: { game: Game; queue: Queue; tests: Experiment[] }): ReactElement | null {
  const { lead } = useRoles();
  const { toast, toastError } = useNotify();
  const actions = useQueue(game);
  const [busy, setBusy] = useState('');
  // Moving or removing a row redraws it, which drops the keyboard focus: put it back where the person was.
  const panel = useRef<HTMLElement>(null);
  const focus = useRef<{ id?: string; action: string } | null>(null);
  const order = queue.items.map((item) => item.id).join();
  useEffect(() => {
    const wanted = focus.current;
    if (!wanted || busy) return;
    focus.current = null;
    const buttons = [...(panel.current?.querySelectorAll<HTMLButtonElement>('button[data-row]') ?? [])].filter((button) => button.dataset.row === wanted.id && !button.disabled);
    (buttons.find((button) => button.dataset.action === wanted.action) ?? buttons[0])?.focus();
  }, [order, busy]);
  const starting = queue.on && !queue.config_paused;
  const plan = useRead<QueuePlan>(queue.items.length ? `${testsPath(game)}/queue/plan` : null);
  const rows = queue.items.flatMap((item) => { const test = tests.find((entry) => entry.id === item.id); return test ? [{ ...item, test }] : []; });
  if (!rows.length) return null;
  const run = async (key: string, work: () => Promise<unknown>) => {
    setBusy(key);
    try { await work(); } catch (error) { toastError(error); } finally { setBusy(''); }
  };
  const settings = (body: { queue_on?: boolean; tests_at_once?: number }) => write(`${configPath(game)}/settings`, { method: 'PUT', body: JSON.stringify(body) });
  const move = (index: number, step: number) => run('order', () => {
    const ids = rows.map((row) => row.id);
    focus.current = { id: ids[index], action: step < 0 ? 'up' : 'down' };
    const [moved] = ids.splice(index, 1);
    ids.splice(index + step, 0, moved!);
    return actions.order(ids);
  });
  const choices = CHOICES.includes(queue.at_once) ? CHOICES : [...CHOICES, queue.at_once];
  return (
    <section ref={panel} className="panel xp-queue" aria-label="Queue">
      <div className="panel-header">
        <h2>Queue <span className="count">{rows.length}</span>{queue.config_paused ? <> <Tag kind="bad">Config paused</Tag></> : queue.on ? null : <> <Tag kind="warn">Paused</Tag></>}</h2>
        {lead ? <div className="xp-inline">
          <select aria-label="Tests running at once" title="The queue starts a test when fewer than this are running. Tests that run together share the players equally, so each one takes longer." value={queue.at_once} disabled={!!busy}
            onChange={(event) => void run('settings', async () => { const count = Number(event.target.value); await settings({ tests_at_once: count }); toast(`The queue keeps ${count} test${count === 1 ? '' : 's'} running.`); })}>
            {choices.map((count) => <option key={count} value={count}>{`Keep ${count} running`}</option>)}
          </select>
          <Button loading={busy === 'pause'} loadingLabel={queue.on ? 'Pausing…' : 'Resuming…'} disabled={!!busy} onClick={() => void run('pause', async () => { await settings({ queue_on: !queue.on }); toast(queue.on ? 'Queue paused. Running tests go on.' : 'Queue resumed.'); })}>{queue.on ? 'Pause queue' : 'Resume queue'}</Button>
        </div> : null}
      </div>
      <div className="table-wrap"><table className="xp-table xp-stack">
        <thead><tr>
          <th className="num">Order</th><th>Test</th><th>Goal</th>
          {starting ? <th title="When the tests before it have their answer. A test with an answer stops for the next one and waits under To decide.">Starts</th> : null}
          <th title="How long it needs at today’s traffic, up to its longest length">Takes</th>
          {lead ? <th><span className="sr-only">Move or remove</span></th> : null}
        </tr></thead>
        <tbody>{rows.map(({ id, reason, test }, index) => {
          const times = plan.data?.items.find((item) => item.id === id);
          return (
            <tr key={id}>
              <td className="num" data-label="Order">{index + 1}</td>
              <td><Link className="xp-name" to={gamePath(game, 'tests')} search={{ test: id }}>{test.name}</Link>{test.via === 'ai' ? <> <Tag kind="accent">AI</Tag></> : null}</td>
              <td data-label="Goal">{metricLabel(test.goal)}</td>
              {starting ? <td className="xp-queue-starts" data-label="Starts">{reason ? <span><Tag kind="warn">On hold</Tag> {reason}</span> : startsWords(times)}</td> : null}
              <td className="xp-queue-takes" data-label="Takes">{takesWords(times)}</td>
              {lead ? <td className="xp-move">
                <button type="button" className="icon-button" aria-label={`Move up: ${test.name}`} title="Move up" data-row={id} data-action="up" disabled={!index || !!busy} onClick={() => void move(index, -1)}><span aria-hidden="true">↑</span></button>
                <button type="button" className="icon-button" aria-label={`Move down: ${test.name}`} title="Move down" data-row={id} data-action="down" disabled={index === rows.length - 1 || !!busy} onClick={() => void move(index, 1)}><span aria-hidden="true">↓</span></button>
                <button type="button" className="icon-button" aria-label={`Remove from queue: ${test.name}`} title="Remove from queue" data-row={id} data-action="remove" disabled={!!busy} onClick={() => { focus.current = { id: (rows[index + 1] ?? rows[index - 1])?.id, action: 'remove' }; void run('remove', () => actions.remove(id, test.name, index)); }}><span aria-hidden="true">×</span></button>
              </td> : null}
            </tr>
          );
        })}</tbody>
      </table></div>
    </section>
  );
}
