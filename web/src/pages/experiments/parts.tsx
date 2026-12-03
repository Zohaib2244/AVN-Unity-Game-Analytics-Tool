// Pieces the Config, Audiences and Tests pages share: who may do what, the page tabs, a folded settings
// row, a value field that follows the variable's type, and the reads they all need.
import { useEffect, useState, type KeyboardEvent, type ReactElement, type ReactNode } from 'react';
import { useRead } from '@/api';
import { useSession } from '@/app/session';
import { gameURL } from '@/lib/games';
import { storeGet, storeSet } from '@/lib/store';
import type { Game } from '@/lib/types';
import { Disclosure, useDisclosures } from '../player/Disclosure';
import type { AudienceList, ConfigOverview, VarType } from './types';

export const configPath = (game: Game): string => `${gameURL(game)}/remote-config`;
export const audiencesPath = (game: Game): string => `${gameURL(game)}/audiences`;
export const testsPath = (game: Game): string => `${gameURL(game)}/experiments`;

export const useConfig = (game: Game) => useRead<ConfigOverview>(configPath(game));
export const useAudiences = (game: Game) => useRead<AudienceList>(audiencesPath(game));

/** Members read and draft; leads (and admins) publish, start, decide and approve; admins set the AI. */
export function useRoles(): { lead: boolean; admin: boolean } {
  const { canManageGames, me } = useSession();
  return { lead: canManageGames, admin: !!me.is_admin };
}

/** `value`, once it has stopped changing for `ms` (for reads that follow typing). */
export function useDebounced<T>(value: T, ms = 500): T {
  const [settled, setSettled] = useState(value);
  const key = JSON.stringify(value);
  useEffect(() => { const timer = setTimeout(() => setSettled(value), ms); return () => clearTimeout(timer); }, [key, ms]); // eslint-disable-line react-hooks/exhaustive-deps
  return settled;
}

/** The last 30 days, for the event catalog the rule editors offer. */
export const catalogPath = (game: Game): string => {
  const end = new Date().toISOString().slice(0, 10);
  const start = new Date(Date.now() - 29 * 86_400_000).toISOString().slice(0, 10);
  return `${gameURL(game)}/insights/catalog?${new URLSearchParams({ start, end })}`;
};

/** The one line shown where a lead-only action would be. */
export const LEAD_ONLY = 'A team lead does this.';

/** The page's views as one row of tabs, remembered per game. */
export function useTab<T extends string>(game: Game, page: string, keys: readonly T[], initial: T): [T, (next: T) => void] {
  const storeKey = `avn-${page}-tab-${game.id}`;
  const [tab, setTab] = useState<T>(() => {
    const saved = storeGet<string>(storeKey);
    return keys.includes(saved as T) ? (saved as T) : initial;
  });
  return [tab, (next) => { setTab(next); storeSet(storeKey, next); }];
}

export function Tabs<T extends string>({ label, tabs, active, onChange }: { label: string; tabs: Array<{ key: T; title: string; count?: number | null }>; active: T; onChange: (next: T) => void }): ReactElement {
  const onKey = (event: KeyboardEvent<HTMLDivElement>) => {
    const step = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0;
    if (!step) return;
    event.preventDefault();
    const index = tabs.findIndex((tab) => tab.key === active);
    const next = tabs[(index + step + tabs.length) % tabs.length]!.key;
    onChange(next);
    document.getElementById(`tab-${label}-${next}`)?.focus();
  };
  return (
    <div className="setup-tabs xp-tabs" role="tablist" aria-label={label} onKeyDown={onKey}>
      {tabs.map((tab) => (
        <button key={tab.key} type="button" className="setup-tab" role="tab" id={`tab-${label}-${tab.key}`} aria-selected={active === tab.key} tabIndex={active === tab.key ? 0 : -1} onClick={() => onChange(tab.key)}>
          <span>{tab.title}</span>{tab.count ? <span className="count">{tab.count}</span> : null}
        </button>
      ))}
    </div>
  );
}

/** A settings row that opens; its body is drawn only while open. */
export function Fold({ storageKey, name, title, summary, children }: { storageKey: string; name: string; title: string; summary?: string; children: ReactNode }): ReactElement {
  const disclosures = useDisclosures(storageKey);
  const open = disclosures.isOpen(name, false);
  return (
    <Disclosure name={name} disclosures={disclosures} className="settings-fold" summaryClassName="settings-fold-head" summary={<><strong>{title}</strong>{summary ? <span className="muted">{summary}</span> : null}</>}>
      <div className="settings-fold-body">{open ? children : null}</div>
    </Disclosure>
  );
}

/** An input for one value of a variable: true/false as a choice, JSON as a text box, the rest as a line. */
export function ValueField({ id, type, value, onChange, allowed, disabled, label }: { id: string; type: VarType; value: string; onChange: (text: string) => void; allowed?: unknown[] | null; disabled?: boolean; label?: string }): ReactElement {
  if (type === 'bool') return (
    <select id={id} aria-label={label} value={value === 'true' || value === 'false' ? value : ''} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
      <option value="" disabled>Choose…</option><option value="true">true</option><option value="false">false</option>
    </select>
  );
  if (allowed?.length && allowed.length <= 7) return (
    <select id={id} aria-label={label} value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
      <option value="" disabled>Choose…</option>{allowed.map((item) => <option key={String(item)} value={String(item)}>{String(item)}</option>)}
    </select>
  );
  if (type === 'json') return <textarea id={id} aria-label={label} className="xp-json" value={value} disabled={disabled} spellCheck={false} onChange={(event) => onChange(event.target.value)} />;
  return <input id={id} aria-label={label} value={value} disabled={disabled} inputMode={type === 'int' || type === 'float' ? 'decimal' : undefined} onChange={(event) => onChange(event.target.value)} />;
}

/** Label/value rows (the settings-page facts). */
export function Facts({ rows }: { rows: Array<[ReactNode, ReactNode]> }): ReactElement {
  return <dl className="settings-facts">{rows.map(([term, value], index) => <div key={index}><dt>{term}</dt><dd>{value}</dd></div>)}</dl>;
}
