import { afterEach, expect, it, vi } from 'vitest';
import { affectedRead, freshnessMs, queryClient, readKey, write } from './queries';

afterEach(() => { queryClient.clear(); vi.unstubAllGlobals(); vi.useRealTimers(); });

it('keeps unrelated games fresh but invalidates derived data after mapping edits', () => {
  expect(affectedRead('/v1/games/a/dictionary/start/mappings', '/v1/games/a/insights/summary?days=30')).toBe(true);
  expect(affectedRead('/v1/games/a/dictionary/start/mappings', '/v1/games/b/insights/summary')).toBe(false);
  expect(affectedRead('/v1/workspaces/w/analytics-thresholds', '/v1/games/b/insights/summary')).toBe(true);
});

it('refreshes saved funnels without recalculating dashboard data', async () => {
  const saved = '/v1/games/a/insights/funnels';
  const summary = '/v1/games/a/insights/summary';
  queryClient.setQueryData(readKey(saved), []);
  queryClient.setQueryData(readKey(summary), { players: 10 });
  vi.stubGlobal('fetch', async () => new Response('{}', { status: 200 }));
  await write(saved + '/one', { method: 'PUT', body: '{}' });
  expect(queryClient.getQueryState(readKey(saved))?.isInvalidated).toBe(true);
  expect(queryClient.getQueryState(readKey(summary))?.isInvalidated).toBe(false);
});

it('reconciles uncertain write failures without invalidating other games', async () => {
  const a = '/v1/games/a/dictionary';
  const b = '/v1/games/b/dictionary';
  queryClient.setQueryData(readKey(a), []);
  queryClient.setQueryData(readKey(b), []);
  vi.stubGlobal('fetch', async () => { throw new Error('connection lost'); });
  await expect(write(a, { method: 'PUT' })).rejects.toThrow();
  expect(queryClient.getQueryState(readKey(a))?.isInvalidated).toBe(true);
  expect(queryClient.getQueryState(readKey(b))?.isInvalidated).toBe(false);
});

it('keeps configuration longer while counts remain live and analytics stay short lived', () => {
  expect(freshnessMs('/v1/games/a/dictionary')).toBe(300000);
  expect(freshnessMs('/v1/games/a/insights/summary')).toBe(30000);
  expect(freshnessMs('/v1/games/a/health')).toBe(0);
});

it('refreshes player group counts after save, deletion and Undo', () => {
  for (const suffix of ['', '/one', '/one/restore']) {
    expect(affectedRead(`/v1/games/a/insights/group-library${suffix}`, '/v1/games/a/insights/player-group-counts?start=2026-10-01')).toBe(true);
    expect(affectedRead(`/v1/games/a/insights/group-library${suffix}`, '/v1/games/b/insights/player-group-counts')).toBe(false);
  }
});

it('marks the repeats of a polled read as background, but not the first load or a Refresh', async () => {
  const { QueryObserver } = await import('@tanstack/react-query');
  const { BACKGROUND_HEADER, personAsked, readFn, refreshAll } = await import('./queries');
  personAsked(0); // a save in an earlier test
  const marks: string[] = [];
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    marks.push(`${path} ${new Headers(init.headers).get(BACKGROUND_HEADER)}`);
    return new Response('{}', { status: 200 });
  });
  const path = '/v1/games/a/health/live';
  const polled = new QueryObserver(queryClient, { queryKey: readKey(path), queryFn: readFn(path), refetchInterval: 60000 });
  const stop = polled.subscribe(() => {});
  await vi.waitFor(() => expect(polled.getCurrentResult().data).toBeDefined());
  await polled.refetch();
  await refreshAll();
  const once = '/v1/games/a/insights/summary';
  const plain = new QueryObserver(queryClient, { queryKey: readKey(once), queryFn: readFn(once) });
  const stopPlain = plain.subscribe(() => {});
  await vi.waitFor(() => expect(marks).toHaveLength(4));
  stop(); stopPlain();
  // First load, the page polling by itself, the person's Refresh, then an ordinary read.
  expect(marks).toEqual([`${path} null`, `${path} 1`, `${path} null`, `${once} null`]);
});
