// Usage counts only what a person did (rules R7.2): the Games page reads every game's live state on
// every load, so those reads are always marked as background and add no page reads to any game.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { BACKGROUND_HEADER } from '@/api/queries';
import { useLive } from './live';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('reads all listed games’ live states in one background request', async () => {
  const games = Array.from({ length: 5 }, (_, index) => ({ id: `game-${index}` }));
  const data = Object.fromEntries(games.map(({ id }, index) => [id, {
    now: '2026-12-02T12:00:00Z', last_event_at: null, events_24h: index,
  }]));
  const fetch = vi.fn(async (_path: string, _init: RequestInit) => new Response(JSON.stringify(data)));
  vi.stubGlobal('fetch', fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const { result } = renderHook(() => useLive(games), { wrapper });
  await waitFor(() => expect([...result.current.values()].map((live) => live.data)).toEqual(Object.values(data)));
  expect(fetch).toHaveBeenCalledTimes(1);
  const [path, init] = fetch.mock.calls[0]!;
  const url = new URL(path, 'https://example.test');
  expect(url.pathname).toBe('/v1/health/live');
  expect(url.searchParams.getAll('games')).toEqual(games.map(({ id }) => id));
  expect(new Headers(init.headers).get(BACKGROUND_HEADER)).toBe('1');
  client.clear();
});
