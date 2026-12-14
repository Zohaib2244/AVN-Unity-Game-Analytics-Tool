import { daysBetween, localTimezoneOffset } from '@/lib/format';
import type { Game } from '@/lib/types';
import type { VarType } from '../experiments/types';
import type { Chip } from '../players/chips';

type CurrentBuild = {
  app_version: string; build: string; first_seen: string; sdk_version: string | null; plugin_version: string | null;
};
type ConfigValue = {
  key: string; type: VarType; default: unknown; allowed?: unknown[] | null; overrides: number; live: boolean; description: string;
};
export type AboutConfig = { on: false } | {
  on: true; version: number | null; published_at: string | null; actor: string | null; paused: boolean; values: ConfigValue[];
};
export type AboutEvent = {
  name: string; description: string; documented: boolean; hidden: boolean; count: number; players: number;
  first_seen: string | null; last_seen: string | null; first_version: string | null; last_version: string | null;
  in_current: boolean; params: Array<{ key: string; description: string; values: string[] }>;
};
export type AboutData = {
  game: Pick<Game, 'id' | 'name' | 'bundle_id' | 'platform' | 'notes'>;
  first_event_at: string | null; last_event_at: string | null; builds: number; current: CurrentBuild | null;
  config: AboutConfig; events: AboutEvent[]; more_events: number;
};

export function searchEvents(events: AboutEvent[], search: string, exactName?: string): AboutEvent[] {
  const needle = search.trim().toLowerCase();
  if (exactName !== undefined) return events.filter((event) => event.name === exactName);
  if (!needle) return events;
  return events.filter((event) => event.name.toLowerCase().includes(needle) || event.description.toLowerCase().includes(needle));
}

export function eventPlayerSearch(event: AboutEvent, offset = localTimezoneOffset()): Record<string, string> | undefined {
  if (!event.players || !event.first_seen || !event.last_seen) return;
  const first = Date.parse(event.first_seen);
  const last = Date.parse(event.last_seen);
  if (!Number.isFinite(first) || !Number.isFinite(last) || first > last) return;
  // Use the same fixed local offset as the Players API so the first and last events are inside the range.
  const day = (at: number) => new Date(at + offset * 60000).toISOString().slice(0, 10);
  const from = day(first);
  const to = day(last);
  // The Players API accepts at most 366 days in one request.
  if (daysBetween(from, to) > 365) return;
  const chip: Chip = { kind: 'event', event: event.name };
  return { chip: JSON.stringify(chip), event_from: from, event_to: to };
}
