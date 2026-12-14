import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ToastProvider } from '@avn/ui';
import { afterEach, expect, it, vi } from 'vitest';
import { affectedRead } from '@/api/queries';
import type { Game } from '@/lib/types';
import { HistoryPage } from './History';
import type { AboutData } from './history/aboutModel';
import type { History } from './history/model';

const at = '2026-12-01T15:00:00Z';
const game: Game = { id: 'demo', name: 'Hazelnut Valley', bundle_id: 'com.example.hazelnut', platform: 'android', created_at: at, events: 5 };
const path = '/games/demo/history';
const eventName = 'LEVEL_ANALYSIS/Finished & Saved';
const about: AboutData = {
  game, first_event_at: at, last_event_at: at, builds: 1,
  current: { app_version: '1.4', build: '42', first_seen: at, sdk_version: null, plugin_version: null },
  config: { on: false }, more_events: 0,
  events: [
    { name: eventName, description: 'Finishes a level', documented: true, hidden: false, count: 5, players: 2, first_seen: at, last_seen: at, first_version: '1.4', last_version: '1.4', in_current: true, params: [{ key: 'STATE', description: 'How the level ended', values: ['Finished'] }] },
    { name: 'DAILY_REWARD', description: '', documented: false, hidden: false, count: 0, players: 0, first_seen: null, last_seen: null, first_version: null, last_version: null, in_current: false, params: [] },
  ],
};
const timeline: History = {
  entries: [
    { type: 'build', at, app_version: '1.4', build: '42', players: 2, notes: null, changes: [], built_at: null, events_added: [eventName] },
    { type: 'build', at: '2026-11-01T15:00:00Z', app_version: '1.2', build: '38', players: 8, notes: 'First test build', changes: [], built_at: null },
    { type: 'dictionary', at, actor: 'Team', action: 'edited', names: ['LEVEL_ANALYSIS'], more: 2 },
  ],
  more: 0, small_builds_left_out: 0,
};

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

function open(url: string) {
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  const fetchMock = vi.fn(async (apiPath: string) => new Response(JSON.stringify(apiPath.endsWith('/about') ? about : timeline)));
  vi.stubGlobal('fetch', fetchMock);
  const queryClient = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false, gcTime: 0 } } });
  const root = createRootRoute({
    component: () => <QueryClientProvider client={queryClient}><ToastProvider><Outlet /></ToastProvider></QueryClientProvider>,
    validateSearch: (search: Record<string, unknown>) => Object.fromEntries(Object.entries(search).map(([key, value]) => [key, String(value)])),
  });
  const section = createRoute({ getParentRoute: () => root, path: '/games/$gameId/$section', component: () => <HistoryPage game={game} /> });
  const history = createMemoryHistory({ initialEntries: [url] });
  const router = createRouter({ routeTree: root.addChildren([section]), history });
  render(<RouterProvider router={router} />);
  return { fetchMock, history, user: userEvent.setup() };
}

it('switches tabs by keyboard, changes the URL, and restores Versions on Back', async () => {
  const { fetchMock, user, history } = open(`${path}?other=kept`);
  const timelineTab = await screen.findByRole('tab', { name: 'Versions', selected: true });
  await screen.findByText('New events');
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(fetchMock.mock.calls[0]?.[0]).toBe('/v1/games/demo/history');
  timelineTab.focus();
  await user.keyboard('{ArrowRight}');
  expect(await screen.findByRole('tab', { name: 'About', selected: true })).toHaveFocus();
  expect(await screen.findByRole('table', { name: 'Events' })).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Add note' })).not.toBeInTheDocument();
  expect(new URLSearchParams(history.location.search)).toEqual(new URLSearchParams('other=kept&tab=about'));
  expect(fetchMock.mock.calls[1]?.[0]).toBe('/v1/games/demo/about');
  history.back();
  expect(await screen.findByRole('tab', { name: 'Versions', selected: true })).toBeVisible();
  expect(history.location.search).toBe('?other=kept');
});

it('shows one version at a time, with what happened while it was out', async () => {
  const { history, user } = open(path);
  expect(await screen.findByRole('heading', { name: 'Version 1.4 (42)' })).toBeInTheDocument();
  expect(screen.getByText('Dictionary edited')).toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: /^1\.2 \(38\)/ }));
  expect(await screen.findByRole('heading', { name: 'Version 1.2 (38)' })).toBeInTheDocument();
  expect(screen.getByText('First test build')).toBeInTheDocument();
  expect(screen.queryByText('Dictionary edited')).not.toBeInTheDocument();
  expect(new URLSearchParams(history.location.search).get('v')).toBe('1.2+38');
});

it('opens a linked event from a version and shows its parameters', async () => {
  const { history, user } = open(path);
  await screen.findByText('New events');
  expect(screen.getByText('Dictionary edited')).toBeInTheDocument();
  expect(screen.getByRole('link', { name: 'LEVEL_ANALYSIS' })).toHaveAttribute('href', '/games/demo/dictionary?event=LEVEL_ANALYSIS');
  await user.click(screen.getByRole('link', { name: eventName }));
  expect(new URLSearchParams(history.location.search).get('event')).toBe(eventName);
  expect(await screen.findByRole('button', { name: eventName, expanded: true })).toBeVisible();
  expect(screen.getByRole('table', { name: 'Parameters' })).toBeVisible();
  await user.clear(screen.getByRole('searchbox', { name: 'Search events' }));
  expect(screen.getByText('Never received')).toBeVisible();
  expect(screen.getByRole('link', { name: 'Event dictionary' })).toHaveAttribute('href', '/games/demo/dictionary?event=DAILY_REWARD');
});

it('starts on About from its URL and clears the tab parameter when returning to Versions', async () => {
  const { fetchMock, history, user } = open(`${path}?tab=about`);
  expect(await screen.findByRole('tab', { name: 'About', selected: true })).toBeVisible();
  await waitFor(() => expect(fetchMock.mock.calls[0]?.[0]).toBe('/v1/games/demo/about'));
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(screen.queryByText('Remote Config')).not.toBeInTheDocument();
  await user.click(screen.getByRole('tab', { name: 'Versions' }));
  expect(history.location.href).toBe(path);
  expect(await screen.findByRole('button', { name: 'Add note' })).toBeVisible();
});

it('shows only two of a long sample value and lets long names wrap after underscores', async () => {
  const ids = ['a', 'b', 'c'].map((letter) => letter.repeat(32));
  const event = about.events[0]!;
  const original = event.params;
  event.params = [{ key: 'ATTEMPT_ID', description: '', values: ids }, { key: 'LEVEL', description: '', values: ['1', '2', '3'] }];
  try {
    const { user } = open(`${path}?tab=about`);
    await user.click(await screen.findByRole('button', { name: eventName }));
    expect(screen.getByText(ids[1]!)).toBeVisible();
    expect(screen.queryByText(ids[2]!)).not.toBeInTheDocument();
    expect(screen.getByText('3')).toBeVisible();
    const name = [...document.querySelectorAll('.game-info-params th code')].find((code) => code.textContent === 'ATTEMPT_ID');
    expect(name?.querySelectorAll('wbr')).toHaveLength(1);
  } finally {
    event.params = original;
  }
});

it('lists what waits for the next build, and marks one done', async () => {
  const item = { id: 'n1', title: 'Make level 9 easier', why: 'Many quit there', status: 'open', version: '', actor: 'mcp:Manager', created_at: at, updated_at: at };
  const sent: Array<[string, string, unknown]> = [];
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  const { fetchMock, user } = open(`${path}?tab=next`);
  fetchMock.mockImplementation(async (apiPath: string, options?: RequestInit) => {
    if (options?.method && options.method !== 'GET') { sent.push([options.method, apiPath, JSON.parse(String(options.body))]); return new Response(JSON.stringify(item)); }
    return new Response(JSON.stringify({ open: sent.length ? [] : [item], closed: [], more_closed: 0 }));
  });
  expect(await screen.findByRole('tab', { name: 'Next build', selected: true })).toBeVisible();
  await user.click(await screen.findByRole('button', { name: 'Done: Make level 9 easier' }));
  await waitFor(() => expect(sent).toEqual([['PATCH', '/v1/games/demo/next-build/n1', { status: 'done' }]]));
  expect(await screen.findByRole('button', { name: 'Undo' })).toBeInTheDocument();
  // The app's own cache must read the list again after that change.
  expect(affectedRead('/v1/games/demo/next-build/n1', '/v1/games/demo/next-build')).toBe(true);
});
