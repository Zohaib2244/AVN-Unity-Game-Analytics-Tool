// "Install source": keep only players from one media source, one campaign of a media source, or players
// with no install record. Sent as source= (+ campaign=) / no_install_record= (segments.py on the server),
// so it is offered only on pages whose reads honour it. Remembered per game in this browser.
import { useMemo, useRef, useState, type ReactElement } from 'react';
import { Popover, SingleSelect } from '@avn/ui';
import { useRead } from '@/api';
import { filterQuery, type ActiveFilters } from '@/lib/filters';
import { gameURL } from '@/lib/games';
import { useStored } from '@/lib/store';
import type { AcquisitionReport, Game } from '@/lib/types';
import { campaignText, sourceName } from '@/lib/sources';
import { Ico } from './icons';

/** A campaign is always under its media source (`source`); a choice saved before that has none. */
export type InstallChoice = { kind: 'all' } | { kind: 'source'; value: string } | { kind: 'campaign'; value: string; source?: string } | { kind: 'none' };
const ALL: InstallChoice = { kind: 'all' };
const NO_RECORD = 'No install record';
const ORGANIC = 'Organic';

export const installKey = (game: Pick<Game, 'id'>): string => `avn-install-source-${game.id}`;

function clean(value: unknown): InstallChoice {
  const choice = value as Partial<{ kind: string; value: string }> | null;
  if (choice?.kind === 'none') return { kind: 'none' };
  if (choice?.kind === 'source' && typeof choice.value === 'string' && choice.value) return { kind: 'source', value: choice.value };
  if (choice?.kind === 'campaign' && typeof choice.value === 'string' && choice.value) {
    const source = (choice as { source?: unknown }).source;
    return typeof source === 'string' && source ? { kind: 'campaign', value: choice.value, source } : { kind: 'campaign', value: choice.value };
  }
  return ALL;
}

/** The query words for a choice, to add after filterQuery. */
export function installParams(choice: InstallChoice): Array<[string, string]> {
  if (choice.kind === 'none') return [['no_install_record', 'true']];
  if (choice.kind === 'campaign') return [...(choice.source ? [['source', choice.source] as [string, string]] : []), ['campaign', choice.value]];
  if (choice.kind === 'source') return [['source', choice.value]];
  return [];
}
export const installText = (choice: InstallChoice): string => (choice.kind === 'all' ? 'All installs' : choice.kind === 'none' ? NO_RECORD : choice.kind === 'source' ? sourceName(choice.value) : campaignText(choice.source, choice.value));

const keyOf = (choice: InstallChoice): string => (choice.kind === 'all' ? 'all' : choice.kind === 'none' ? 'none' : JSON.stringify(choice));

export function useInstallSource(game: Pick<Game, 'id'>): [InstallChoice, (next: InstallChoice) => void] {
  const [stored, setStored] = useStored<unknown>(installKey(game), ALL);
  return [clean(stored), setStored];
}

/** The picker: the media sources this game's players came from in the chosen days, each followed by
 *  its campaigns, then Organic and No install record. */
export function InstallSourcePicker({ game, filters, value, onChange }: { game: Game; filters: ActiveFilters; value: InstallChoice; onChange: (next: InstallChoice) => void }): ReactElement {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  // The acquisition read ignores tz_offset: install days are UTC days.
  const base = `${gameURL(game)}/insights/acquisition?${filterQuery(filters)}`;
  const sources = useRead<AcquisitionReport>(open ? `${base}&group_by=media_source` : null);
  const options = useMemo(() => {
    const paid = (sources.data?.rows ?? []).filter((row) => row.paid && row.installs);
    return [
      { value: 'all', label: 'All installs' },
      ...paid.flatMap((row) => [
        { value: keyOf({ kind: 'source', value: row.value }), label: sourceName(row.value), hint: `media source · ${row.installs}` },
        ...(row.campaigns ?? []).filter((item) => item.installs).map((item) => ({ value: keyOf({ kind: 'campaign', value: item.value, source: row.value }), label: item.value, hint: `${sourceName(row.value)} · ${item.installs}` })),
      ]),
      { value: keyOf({ kind: 'source', value: 'organic' }), label: ORGANIC },
      { value: 'none', label: NO_RECORD, hint: 'attribution never arrived' },
    ];
  }, [sources.data]);
  const current = keyOf(value);
  const choose = (key: string) => {
    setOpen(false);
    onChange(key === 'all' ? ALL : key === 'none' ? { kind: 'none' } : clean(JSON.parse(key)));
  };
  return (
    <>
      <button ref={button} type="button" className={`btn install-source${value.kind === 'all' ? '' : ' on'}`} aria-haspopup="listbox" aria-expanded={open} onClick={() => setOpen((shown) => !shown)}>
        <Ico name="users" size={14} /> {value.kind === 'all' ? 'Install source' : installText(value)} <Ico name="chevron" size={12} />
      </button>
      <Popover position="fixed" open={open} onClose={() => setOpen(false)} anchor={button} width={300}>
        {sources.isLoading ? <p className="small muted pop-note">Reading install sources…</p> : null}
        <SingleSelect options={options} value={current} onChange={choose} />
      </Popover>
    </>
  );
}
