import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';

vi.mock('./editors', () => ({
  VariableDrawer: () => null,
  OverrideDrawer: ({ open, presetKey }: { open: boolean; presetKey?: string }) => (open ? <div role="dialog">new rule for {presetKey}</div> : null),
}));
vi.mock('../experiments/parts', () => ({ useRoles: () => ({ lead: true, admin: true }) }));

import { Parameters, fetchGlance, fullValue } from './Parameters';

afterEach(cleanup);

const variable = (key: string, value: unknown, extra: object = {}) => ({ key, type: typeof value === 'object' ? 'json' : 'int', default: value, min: null, max: null, allowed: null, live: false, description: '', source: '', created_at: '', updated_at: '', archived_at: null, ...extra });
const data = {
  variables: [variable('AdConfig', { a: 1, b: { c: [1, 2, 3] } }, { description: 'Ad settings' }), variable('max_lives', 5, { live: true })],
  overrides: [{ id: 'o1', position: 0, key: 'max_lives', value: 9, note: '', enabled: true, audience_id: null, platforms: ['ios'], countries: [], min_version: null, max_version: null, updated_at: '' }],
  builds: [], requests: [], published_version: 1, unpublished: [], settings: {},
} as never;

const setup = () => render(<Parameters game={{ id: 'g' } as never} data={data} audiences={[]} slot={null} inSlot={() => null} />);

it('lists every variable with its default and conditional values, and searches', async () => {
  const user = userEvent.setup();
  setup();
  expect(screen.getByText('AdConfig')).toBeInTheDocument();
  expect(screen.getByText('max_lives')).toBeInTheDocument();
  await user.type(screen.getByRole('searchbox', { name: 'Search variables' }), 'lives');
  expect(screen.queryByText('AdConfig')).not.toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent('1 of 2');
  await user.clear(screen.getByRole('searchbox', { name: 'Search variables' }));
  await user.type(screen.getByRole('searchbox', { name: 'Search variables' }), 'zzz');
  expect(screen.getByText(/No variable matches/)).toBeInTheDocument();
});

it('opens a row to show the whole JSON value and adds a conditional value for that variable', async () => {
  const user = userEvent.setup();
  setup();
  await user.click(screen.getByRole('button', { name: /AdConfig: show details/ }));
  const region = screen.getByRole('region', { name: 'Default value' });
  expect(region).toHaveTextContent('"c": [');
  expect(within(screen.getByRole('region', { name: 'Conditional values' })).getByText('Everyone gets the default value.')).toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: 'Add conditional value' }));
  expect(screen.getByRole('dialog')).toHaveTextContent('new rule for AdConfig');
});

it('fullValue lays objects over lines and leaves plain values alone', () => {
  expect(fullValue({ a: 1 })).toBe('{\n  "a": 1\n}');
  expect(fullValue(5)).toBe('5');
});

const stats = { totals: { served: 40 }, variables: [{ key: 'max_lives', type: 'int', fetches: 1240, players: 310, value_mix: { default: 900, 'override:abc': 340 }, last_published_change: null }] } as never;

it('shows how often each variable was fetched, and says so when nobody fetched one', async () => {
  const user = userEvent.setup();
  render(<Parameters game={{ id: 'g' } as never} data={data} audiences={[]} slot={null} inSlot={() => null} fetched={{ days: 7, stats }} />);
  const rows = screen.getAllByRole('listitem').filter((item) => item.classList.contains('param'));
  expect(rows[1]).toHaveTextContent('1,240');
  expect(rows[1]).toHaveTextContent('310 players');
  expect(rows[0]).toHaveTextContent('Not fetched');
  await user.click(screen.getByRole('button', { name: /AdConfig: show details/ }));
  expect(within(screen.getByRole('region', { name: 'Fetch status' })).getByText(/No player fetched this variable/)).toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: /max_lives: show details/ }));
  const status = screen.getAllByRole('region', { name: 'Fetch status' })[1]!;
    expect(status).toHaveTextContent('900 Built-in default');
});

it('fetchGlance shows a dash until the game has reported fetches, and nothing when stats could not be read', () => {
  expect(fetchGlance(undefined, 'a')).toEqual({ text: '—', note: '' });
  expect(fetchGlance({ totals: { served: 0 }, variables: [] } as never, 'a')).toEqual({ text: '—', note: '' });
  expect(fetchGlance(stats, 'zzz')).toEqual({ text: 'Not fetched', note: '' });
});
