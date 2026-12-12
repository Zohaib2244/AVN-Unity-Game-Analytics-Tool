// Pieces the Config, Audiences and Tests pages share: who may do what, the page tabs, a folded settings
// row, a value field that follows the variable's type, and the reads they all need.
import { useEffect, useRef, useState, type KeyboardEvent, type ReactElement, type ReactNode } from 'react';
import { Link } from '@tanstack/react-router';
import type { UseQueryResult } from '@tanstack/react-query';
import { Button } from '@avn/ui';
import { errorMessage, errorStatus, useRead } from '@/api';
import { useSession } from '@/app/session';
import { Empty, Heading, QueryRegion } from '@/components/feedback';
import { Pick } from '@/components/Pick';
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

/** The server answers 404 "Remote Config is turned off for this game" until an admin turns the feature on. */
export const isRemoteConfigOff = (error: unknown): boolean => errorStatus(error) === 404 && /turned off/i.test(errorMessage(error, ''));

/** The calm state for that answer: what it means and who can change it. An admin gets the link to the switch; others the line to pass on. */
export function RemoteConfigOff({ onRetry, admin = false }: { onRetry?: () => void; admin?: boolean }): ReactElement {
  const canSwitch = admin;
  const action = canSwitch
    ? <Link className="button primary" to="/experimental">Open Experimental</Link>
    : onRetry ? <Button onClick={onRetry}>Check again</Button> : undefined;
  return (
    <Empty title="Remote Config isn’t on for this game" action={action}>
      {canSwitch ? 'Switch it on for this game under Experimental.' : 'Ask an admin to turn on Remote Config for this game.'}
    </Empty>
  );
}

/** Remote Config pages for a game it is switched off for show the calm state straight away: no reads that would only answer 404. */
export function RemoteConfigGate({ game, title, children }: { game: Game; title: string; children: ReactNode }): ReactElement {
  const { me, refresh } = useSession();
  if (game.features?.remote_config) return <>{children}</>;
  return <><Heading title={title} /><RemoteConfigOff admin={!!me.can_manage_team} onRetry={() => void refresh()} /></>;
}

/** True while this read failed because the feature is off for the game and there is nothing to show yet. */
export const isOff = (query: UseQueryResult<unknown>): boolean => query.data === undefined && query.isError && isRemoteConfigOff(query.error);

/** `QueryRegion` for these pages: the same states, plus the off state in place of a raw error. */
export function Region<T>({ query, ...rest }: { query: UseQueryResult<T>; path?: string | null; skeleton?: ReactNode; children: (data: T) => ReactNode; note?: boolean }): ReactElement {
  const { me } = useSession();
  if (isOff(query)) return <RemoteConfigOff admin={!!me.can_manage_team} onRetry={() => void query.refetch()} />;
  return <QueryRegion query={query} {...rest} />;
}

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
  // One line that scrolls sideways on a narrow screen, with the chosen tab brought into view.
  const bar = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const host = bar.current;
    const chosen = host?.querySelector<HTMLElement>('[aria-selected="true"]');
    if (!host || !chosen || host.scrollWidth <= host.clientWidth) return;
    host.scrollTo?.({ left: Math.max(0, chosen.offsetLeft - (host.clientWidth - chosen.offsetWidth) / 2) });
  }, [active]);
  return (
    <div ref={bar} className="setup-tabs xp-tabs" role="tablist" aria-label={label} onKeyDown={onKey}>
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
  if (type === 'bool') return <Pick plain label={label ?? 'Value'} field={id} value={value === 'true' || value === 'false' ? value : ''} disabled={disabled} options={[{ value: '', label: 'Choose…' }, { value: 'true', label: 'true' }, { value: 'false', label: 'false' }]} onChange={onChange} />;
  if (allowed?.length && allowed.length <= 7) return <Pick plain label={label ?? 'Value'} field={id} value={value} disabled={disabled} options={[{ value: '', label: 'Choose…' }, ...allowed.map((item) => ({ value: String(item), label: String(item) }))]} onChange={onChange} />;
  if (type === 'json') return <textarea id={id} aria-label={label} className="xp-json" value={value} disabled={disabled} spellCheck={false} onChange={(event) => onChange(event.target.value)} />;
  return <input id={id} aria-label={label} value={value} disabled={disabled} inputMode={type === 'int' || type === 'float' ? 'decimal' : undefined} onChange={(event) => onChange(event.target.value)} />;
}

/** Label/value rows (the settings-page facts). */
export function Facts({ rows }: { rows: Array<[ReactNode, ReactNode]> }): ReactElement {
  return <dl className="settings-facts">{rows.map(([term, value], index) => <div key={index}><dt>{term}</dt><dd>{value}</dd></div>)}</dl>;
}
