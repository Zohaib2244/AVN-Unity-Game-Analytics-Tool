// Usage counts only what a person did (rules R7.2): the Games page reads every game's live state on
// every load, so those reads are always marked as background and add no page reads to any game.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { BACKGROUND_HEADER } from '@/api/queries';
import { useLive } from './live';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('reads every listed game’s live state as background, from the first load on', async () => {
  const marks = new Map<string, string | null>();
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    marks.set(path, new Headers(init.headers).get(BACKGROUND_HEADER));
    return new Response(JSON.stringify({ now: '2026-12-02T12:00:00Z', last_event_at: null }), { status: 200 });
  });
  const games = Array.from({ length: 5 }, (_, index) => ({ id: `game-${index}` }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  renderHook(() => useLive(games), { wrapper });
  await waitFor(() => expect(marks.size).toBe(games.length));
  expect([...marks.values()]).toEqual(games.map(() => '1'));
  client.clear();
});
