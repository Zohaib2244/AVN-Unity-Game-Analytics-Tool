// Server data through TanStack Query. Reads are shared and reused for 30 s (`staleTime`), an answer seen
// in the last 10 minutes is shown at once while the new one loads (`placeholderData`), and every write
// invalidates affected reads after writes.
import { QueryClient, keepPreviousData, useQuery, type QueryFunctionContext, type QueryKey, type UseQueryOptions, type UseQueryResult } from '@tanstack/react-query';
import { analyticsRead, request, type RequestOptions } from './client';

export const CACHE_MS = 30000;
export const STALE_MS = 10 * 60 * 1000;

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: { staleTime: CACHE_MS, gcTime: STALE_MS, retry: false, refetchOnWindowFocus: false, refetchOnReconnect: true },
    mutations: { retry: false },
  },
});

/** Event counts (/health) and exports are always fetched live. */
export const cacheable = (path: string): boolean => !path.includes('/health') && !path.includes('/export');

export function freshnessMs(path: string): number {
  if (!cacheable(path)) return 0;
  return /\/games\/[^/]+\/(?:dictionary|insights\/(?:funnels|group-library))$/.test(path.split('?')[0] ?? '') ? 5 * 60 * 1000 : CACHE_MS;
}

/** Unknown/global mutations retain broad invalidation, including account/access changes. */
export function affectedRead(mutation: string, readPath: string): boolean {
  const changed = mutation.split('?')[0] ?? '';
  const target = readPath.split('?')[0] ?? '';
  const match = changed.match(/^(\/v1\/games\/[^/]+)(\/.*)?$/);
  if (!match) return true;
  const [, game, suffix = ''] = match;
  if (!game || suffix === '/move' || suffix.startsWith('/access')) return true;
  if (suffix.startsWith('/insights/group-library') && target === `${game}/insights/player-group-counts`) return true;
  const isolated = suffix.match(/^\/(keys|insights\/(?:funnels|group-library)|nutbot\/chats)(?:\/|$)/);
  if (isolated) return target === '/v1/audit' || target === game + '/' + isolated[1] || target.startsWith(game + '/' + isolated[1] + '/');
  return target === game || target.startsWith(game + '/') || target === '/v1/games' || target === '/v1/audit';
}

/** Sent with reads the page repeats by itself (polling, focus), so Usage doesn't count them as use. */
export const BACKGROUND_HEADER = 'X-AVN-Background';
let personAskedUntil = 0;
/** The next few seconds of refetches were asked for by the person (Refresh, a save). */
export function personAsked(ms = 5000): void { personAskedUntil = Date.now() + ms; }

/** A repeat of a polled read that already has an answer, not asked for by the person. */
export function backgroundRead(client: QueryClient, key: QueryKey): boolean {
  if (Date.now() < personAskedUntil) return false;
  const query = client.getQueryCache().find({ queryKey: key, exact: true });
  return !!query && query.state.data !== undefined && query.observers.some((observer) => !!observer.options.refetchInterval);
}

/** The query function of a read; marks the polled repeats with BACKGROUND_HEADER. `always` marks every
 * fetch: reads made per list item (each game's live state) or on every page load (the account), which
 * are never something the person chose to look at. */
export function readFn<T>(path: string, body?: unknown, always = false) {
  return ({ client, queryKey, signal }: QueryFunctionContext): Promise<T> => {
    const headers = always || backgroundRead(client, queryKey) ? { [BACKGROUND_HEADER]: '1' } : undefined;
    return request<T>(path, body === undefined ? { signal, headers } : { method: 'POST', body: JSON.stringify(body), signal, headers });
  };
}

export type ReadOptions = { background?: boolean; body?: unknown; enabled?: boolean; refetchInterval?: number | false; refetchOnWindowFocus?: boolean | 'always'; keepPrevious?: boolean };

export const readKey = (path: string, body?: unknown): unknown[] => (body === undefined ? ['read', path] : ['read', path, body]);

/** A GET (or an analytics POST read when `body` is given), shared through the query cache. */
export function useRead<T>(path: string | null, options: ReadOptions = {}): UseQueryResult<T> {
  const { background = false, body, enabled = true, refetchInterval = false, refetchOnWindowFocus = false, keepPrevious = true } = options;
  const key = readKey(path ?? '', body);
  const queryOptions: UseQueryOptions<T> = {
    queryKey: key,
    enabled: enabled && path !== null,
    refetchInterval,
    refetchOnWindowFocus,
    staleTime: path ? freshnessMs(path) : CACHE_MS,
    placeholderData: keepPrevious ? keepPreviousData : undefined,
    queryFn: readFn<T>(path ?? '', body, background),
  };
  return useQuery(queryOptions);
}

/** Fetch outside a component (prefetch on hover, one-off reads); shares the same cache. */
export function read<T>(path: string, body?: unknown): Promise<T> {
  return queryClient.fetchQuery<T>({
    queryKey: readKey(path, body),
    staleTime: freshnessMs(path),
    queryFn: ({ signal }) => request<T>(path, body === undefined ? { signal } : { method: 'POST', body: JSON.stringify(body), signal }),
  });
}

export function prefetch(path: string): Promise<void> {
  return queryClient.prefetchQuery({ queryKey: readKey(path), staleTime: freshnessMs(path), queryFn: ({ signal }) => request(path, { signal }) }).catch(() => {});
}

/** Reconcile affected reads, including uncertain failures that may have committed. */
export async function write<T = unknown>(path: string, options: RequestOptions = {}): Promise<T> {
  if (analyticsRead(path, options)) return request<T>(path, options);
  try { return await request<T>(path, options); }
  finally {
    personAsked();
    await queryClient.invalidateQueries({ predicate: (query) => {
      const [kind, readPath] = query.queryKey;
      return kind === 'read' && typeof readPath === 'string' && affectedRead(path, readPath);
    } });
  }
}

export function invalidateAll(): Promise<void> {
  return queryClient.invalidateQueries();
}

/** Refetch everything on screen now (the Refresh button, auto-refresh, coming back online). */
export async function refreshAll(): Promise<void> {
  personAsked();
  await queryClient.invalidateQueries({ refetchType: 'active' });
  markFresh();
}

/* ─── Freshness: when the page last got fresh data ─── */
let lastUpdated = Date.now();
const freshListeners = new Set<() => void>();
export const freshness = {
  get: () => lastUpdated,
  subscribe(listener: () => void) { freshListeners.add(listener); return () => { freshListeners.delete(listener); }; },
};
export function markFresh(): void { lastUpdated = Date.now(); freshListeners.forEach((listener) => listener()); }
