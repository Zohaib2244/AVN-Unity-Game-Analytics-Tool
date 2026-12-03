import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { Game } from '@/lib/types';
import { LiveEventsPage } from './LiveEvents';
import type { LiveEvent } from './live/model';

const game: Game = { id: 'g1', name: 'Hazelnut Valley', bundle_id: 'com.example.hazelnut', platform: 'android', created_at: '' };
const player = 'a-player-id-too-long-to-show-in-the-table';
const entry = { server_ts: '2026-11-01T13:00:00Z', client_ts: '2026-11-01T13:00:00Z', session_id: null, app_version: '1', environment: 'test', params: {} };
const events: LiveEvent[] = [
  { ...entry, cursor: 1, event_id: 'one', name: 'First event', user_id: player, device_id: 'test-device' },
  { ...entry, cursor: 2, event_id: 'two', name: 'Second event', user_id: null, device_id: 'second-device' },
];
const { request, toast } = vi.hoisted(() => ({ request: vi.fn(), toast: vi.fn() }));
vi.mock('@/api', () => ({ request, BACKGROUND_HEADER: 'X-AVN-Background' }));
vi.mock('@/components/feedback', async (original) => ({
  ...await original<typeof import('@/components/feedback')>(),
  useNotify: () => ({ toast }),
}));

beforeEach(() => {
  request.mockImplementation(async (path: string) => {
    const params = new URL(path, 'http://localhost').searchParams;
    const chosen = params.get('player');
    const hidden = new Set(params.getAll('exclude_player'));
    return {
      cursor: 2,
      events: params.has('after') ? [] : events.filter((item) =>
        !hidden.has(item.user_id || item.device_id || '—') && (!chosen || item.user_id === chosen || item.device_id === chosen)),
    };
  });
});
afterEach(() => { cleanup(); localStorage.clear(); vi.clearAllMocks(); });

async function firstRow() {
  return within(await screen.findByRole('row', { name: /First event/ }));
}

it('copies the full player ID and shows a tick without expanding the row or toasting', async () => {
  const user = userEvent.setup();
  const writeText = vi.spyOn(navigator.clipboard, 'writeText');
  render(<LiveEventsPage game={game} />);
  const row = await firstRow();
  await user.click(row.getByRole('button', { name: 'Copy player ID' }));
  expect(writeText).toHaveBeenCalledWith(player);
  expect(row.getByRole('button', { name: 'Copied' })).toBeInTheDocument();
  expect(screen.queryByText('Received')).not.toBeInTheDocument();
  expect(toast).not.toHaveBeenCalled();
});

it('sets the existing player search and asks the server for that player', async () => {
  const user = userEvent.setup();
  render(<LiveEventsPage game={game} />);
  await user.click((await firstRow()).getByRole('button', { name: 'Only this player' }));
  expect(screen.getByRole('searchbox')).toHaveValue(player);
  expect(request.mock.calls.some(([path]) => new URL(path, 'http://localhost').searchParams.get('player') === player)).toBe(true);
  expect(await screen.findByText('First event')).toBeVisible();
  expect(screen.queryByText('Second event')).not.toBeInTheDocument();
});

it('hides and unhides specific players, remembers them per game, and clears all from the chip', async () => {
  const user = userEvent.setup();
  const view = render(<LiveEventsPage game={game} />);
  await user.click((await firstRow()).getByRole('button', { name: 'Hide this player' }));
  expect(screen.queryByText('First event')).not.toBeInTheDocument();
  expect(screen.getByText('Second event')).toBeVisible();
  expect(screen.getByRole('button', { name: 'Hiding 1 player' })).toBeVisible();
  view.unmount();
  const other = render(<LiveEventsPage game={{ ...game, id: 'g2' }} />);
  expect(await screen.findByText('First event')).toBeVisible();
  other.unmount();
  render(<LiveEventsPage game={game} />);
  await screen.findByText('Second event');
  expect(screen.queryByText('First event')).not.toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: 'Hiding 1 player' }));
  await user.click(screen.getByRole('button', { name: `Unhide ${player}` }));
  expect(await screen.findByText('First event')).toBeVisible();
  await user.click((await firstRow()).getByRole('button', { name: 'Hide this player' }));
  await user.click(screen.getByRole('button', { name: 'Show all hidden players' }));
  expect(await screen.findByText('First event')).toBeVisible();
});

it('drops an answer that arrives after Pause', async () => {
  const user = userEvent.setup();
  render(<LiveEventsPage game={game} />);
  await firstRow();
  let answer: (page: { cursor: number; events: LiveEvent[] }) => void = () => {};
  request.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
  // The next poll is on its way when Pause is pressed.
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(2), { timeout: 4000 });
  await user.click(screen.getByRole('button', { name: 'Pause' }));
  answer({ cursor: 3, events: [{ ...entry, cursor: 3, event_id: 'late', name: 'Late event', user_id: null, device_id: 'test-device' }] });
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(screen.queryByText('Late event')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Resume' })).toBeVisible();
  expect(screen.getByText('Paused')).toBeVisible();
});
