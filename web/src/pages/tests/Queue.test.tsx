import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({ write: vi.fn(), plan: undefined as unknown, lead: true, toast: vi.fn(), toastError: vi.fn() }));
vi.mock('@/api', () => ({ write: api.write, errorMessage: (error: Error) => error.message, useRead: () => ({ data: api.plan }) }));
vi.mock('@/components/feedback', () => ({ useNotify: () => ({ toast: api.toast, toastError: api.toastError }) }));
vi.mock('@tanstack/react-router', () => ({ Link: ({ children }: { children: unknown }) => <a href="#test">{children as string}</a> }));
vi.mock('../experiments/parts', () => ({ useRoles: () => ({ lead: api.lead, admin: false }), testsPath: () => '/tests', configPath: () => '/config' }));

import { QueuePanel } from './Queue';
import { startsWords, takesWords } from './model';

const entry = (id: string, reason: string | null = null) => ({ id, added_by: 'lead', added_at: '', reason });
const tests = ['a', 'b', 'c'].map((id) => ({ id, name: `Test ${id}`, goal: 'retention_d1', via: 'person', status: 'draft' }));
const queue = { on: true, config_paused: false, at_once: 1, items: [entry('a'), entry('b', 'Waits for your decision on “X”: same variable.'), entry('c')] };
const show = (value: object = queue) => render(<QueuePanel game={{ id: 'g', name: 'G' } as never} queue={value as never} tests={tests as never} />);

beforeEach(() => {
  api.lead = true;
  api.plan = { items: [{ id: 'a', days: 14, most: false, starts_in: { days: 10, most: false } }, { id: 'b', days: 42, most: true, starts_in: null, after: null }, { id: 'c', days: 7, most: false, starts_in: { days: 24, most: false } }] };
  api.write.mockReset().mockResolvedValue({ items: [] }); api.toast.mockReset(); api.toastError.mockReset();
});
afterEach(cleanup);

describe('QueuePanel', () => {
  it('says when each test starts, how long it takes and what holds one back', () => {
    show();
    const rows = screen.getAllByRole('row').slice(1).map((row) => row.textContent);
    expect(rows[0]).toContain('In about 10 days'); expect(rows[0]).toContain('About 14 days');
    expect(rows[1]).toContain('On hold Waits for your decision on “X”'); expect(rows[1]).toContain('Up to 42 days');
    expect(rows[2]).toContain('In about 24 days');
  });

  it('saves a new order, the number at once and a pause', async () => {
    show();
    await userEvent.click(screen.getByRole('button', { name: 'Move up: Test c' }));
    expect(api.write).toHaveBeenLastCalledWith('/tests/queue', { method: 'PUT', body: JSON.stringify({ ids: ['a', 'c', 'b'] }) });
    expect(screen.getByRole('button', { name: 'Move up: Test a' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Move down: Test c' })).toBeDisabled();
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Tests running at once' }), '2');
    expect(api.write).toHaveBeenLastCalledWith('/config/settings', { method: 'PUT', body: JSON.stringify({ tests_at_once: 2 }) });
    await userEvent.click(screen.getByRole('button', { name: 'Pause queue' }));
    expect(api.write).toHaveBeenLastCalledWith('/config/settings', { method: 'PUT', body: JSON.stringify({ queue_on: false }) });
  });

  it('removes a test, and Undo puts it back where it was', async () => {
    show();
    await userEvent.click(screen.getByRole('button', { name: 'Remove from queue: Test a' }));
    expect(api.write).toHaveBeenLastCalledWith('/tests/a/queue', { method: 'DELETE' });
    api.write.mockResolvedValue({ items: [entry('b'), entry('c'), entry('a')] });
    (api.toast.mock.calls.at(-1)![1] as { run: () => void }).run();
    await waitFor(() => expect(api.write).toHaveBeenLastCalledWith('/tests/queue', { method: 'PUT', body: JSON.stringify({ ids: ['a', 'b', 'c'] }) }));
  });

  it('shows members the queue without its controls, and no start times while paused', () => {
    api.lead = false;
    show({ ...queue, on: false });
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    expect(screen.queryByRole('combobox')).toBeNull();
    expect(screen.getByText('Paused')).toBeInTheDocument();
    expect(screen.queryByText('Starts')).toBeNull();
  });

  it('says when Config is paused, which holds the queue', () => {
    show({ ...queue, config_paused: true });
    expect(screen.getByText('Config paused')).toBeInTheDocument();
    expect(screen.queryByText('Starts')).toBeNull();
  });

  it('keeps the keyboard on the moved test and on the next one after a removal', async () => {
    show();
    const up = screen.getByRole('button', { name: 'Move up: Test c' });
    up.focus();
    await userEvent.keyboard('{Enter}');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Move up: Test c' })).toHaveFocus());
    await userEvent.click(screen.getByRole('button', { name: 'Remove from queue: Test a' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Remove from queue: Test b' })).toHaveFocus());
  });

  it('ignores an Undo for a test that was already put back', async () => {
    show();
    await userEvent.click(screen.getByRole('button', { name: 'Remove from queue: Test a' }));
    api.write.mockRejectedValue(new Error('This test is already in the queue'));
    (api.toast.mock.calls.at(-1)![1] as { run: () => void }).run();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(api.toastError).not.toHaveBeenCalled();
  });

  it('takes no space when nothing waits', () => {
    expect(show({ ...queue, items: [] }).container).toBeEmptyDOMElement();
  });
});

describe('queue words', () => {
  it('says about when a test starts and how long it takes', () => {
    const times = (days: number, most: boolean, starts: { days: number; most: boolean } | null) => ({ id: 'a', days, most, starts_in: starts, after: null });
    expect(startsWords(times(1, false, { days: 0, most: false }))).toBe('Soon');
    expect(startsWords(times(1, false, { days: 12, most: false }))).toBe('In about 12 days');
    expect(startsWords(times(1, false, { days: 1, most: true }))).toBe('Within 1 day');
    expect(startsWords(times(1, false, null))).toBe('—');
    expect(startsWords({ ...times(1, false, null), after: 'X' })).toBe('After you decide “X”');
    expect(startsWords(undefined)).toBe('—');
    expect(takesWords(times(42, true, null))).toBe('Up to 42 days');
    expect(takesWords(times(1, false, null))).toBe('About 1 day');
  });
});
