// The History page's words and grouping: what each timeline entry is called, and one heading per day.
import { plural } from '@/lib/format';
import { changeWords } from '../experiments/model';
import type { ConfigChange } from '../experiments/types';

export type NoteKind = 'finding' | 'decision' | 'ads' | 'marketing' | 'store' | 'balance' | 'outage' | 'other';
export const NOTE_KINDS: Record<NoteKind, string> = { finding: 'Finding', decision: 'Decision', ads: 'Ads', marketing: 'Marketing', store: 'Store', balance: 'Balance', outage: 'Outage', other: 'Other' };

export type BuildEntry = { type: 'build'; at: string; app_version: string; build: string; players: number; notes: string | null; changes: string[]; built_at: string | null; commit?: string | null; branch?: string | null; events_added?: string[]; events_stopped?: string[] };
export type ConfigEntry = { type: 'config'; at: string; version: number; actor: string; note: string; changes: ConfigChange[]; paused?: boolean };
export type FeatureEntry = { type: 'feature'; at: string; on: boolean; actor: string };
export type NoteEntry = { type: 'note'; at: string; id: string; kind: NoteKind; title: string; details: string; actor: string };
const DICTIONARY_TITLES = {
  edited: 'Dictionary edited', removed: 'Dictionary removed', confirmed: 'Dictionary confirmed',
  mapped: 'Dictionary mapped', imported: 'Dictionary imported', import_undone: 'Dictionary import undone',
};
export type DictionaryEntry = { type: 'dictionary'; at: string; actor: string; action: keyof typeof DICTIONARY_TITLES; names: string[]; more: number };
export type Entry = BuildEntry | ConfigEntry | FeatureEntry | NoteEntry | DictionaryEntry;
export type History = { entries: Entry[]; more: number; small_builds_left_out: number };

export type HistoryTab = 'timeline' | 'about' | 'next';
export const historyTab = (tab: unknown): HistoryTab => tab === 'about' || tab === 'next' ? tab : 'timeline';

export function buildEventChanges(entry: BuildEntry): Array<{ label: string; names: string[] }> {
  return [
    { label: 'New events', names: entry.events_added ?? [] },
    { label: 'Stopped', names: entry.events_stopped ?? [] },
  ].filter(({ names }) => names.length > 0);
}

export type Shown = 'all' | 'build' | 'config' | 'event' | 'note';
export const shown = (entries: Entry[], filter: Shown): Entry[] =>
  filter === 'all' ? entries : entries.filter((entry) => {
    if (filter === 'event') return entry.type === 'dictionary' || (entry.type === 'build' && buildEventChanges(entry).length > 0);
    return entry.type === filter || (filter === 'config' && entry.type === 'feature');
  });

export function title(entry: Entry): string {
  if (entry.type === 'build') return `Version ${entry.app_version}${entry.build ? ` (${entry.build})` : ''}`;
  if (entry.type === 'config') return entry.paused === true ? 'Config paused' : entry.paused === false ? 'Config sent again' : `Config version ${entry.version}`;
  if (entry.type === 'feature') return `Remote Config turned ${entry.on ? 'on' : 'off'}`;
  if (entry.type === 'dictionary') return DICTIONARY_TITLES[entry.action];
  return entry.title;
}

/** The short fact beside the title: who did it, or how many players have the build. */
export function byLine(entry: Entry): string {
  if (entry.type === 'build') return entry.players ? plural(entry.players, 'player') : 'Not seen in play yet';
  return entry.actor;
}

/** The longer lines under a title. */
export function lines(entry: Entry): string[] {
  if (entry.type === 'build') return entry.changes;
  if (entry.type === 'config') return entry.changes.map(changeWords);
  return [];
}

export function text(entry: Entry): string {
  if (entry.type === 'build') return entry.notes ?? '';
  if (entry.type === 'config') return entry.note;
  if (entry.type === 'note') return entry.details;
  return '';
}

export function byDay(entries: Entry[]): Array<{ day: string; entries: Entry[] }> {
  const days: Array<{ day: string; entries: Entry[] }> = [];
  for (const entry of entries) {
    const day = new Date(entry.at).toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
    const last = days[days.length - 1];
    if (last?.day === day) last.entries.push(entry);
    else days.push({ day, entries: [entry] });
  }
  return days;
}

/** The moment a note is filed under: now for today, else midday of the chosen day. */
export function noteMoment(day: string, now = new Date()): string {
  const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  return (day === today ? now : new Date(`${day}T12:00:00`)).toISOString();
}
