// Countries chosen from a searchable list: the ones this game's players are in come first, with how many
// there are. Any other country can be found by searching, so a game with no players yet can still be set up.
import { useLayoutEffect, useMemo, useRef, useState, type ReactElement } from 'react';
import { useRead } from '@/api';
import { COUNTRY_CODES } from '@/lib/countries';
import type { Facets } from '@/lib/filters';
import { countryName, number } from '@/lib/format';
import { gameURL } from '@/lib/games';
import type { Game } from '@/lib/types';
import { Ico } from './icons';
import { AnchoredPicker } from './AnchoredPicker';

const UNKNOWN = new Set(['XX', 'T1', 'unknown', '']);
const YEAR = 365 * 86_400_000;

const seenPath = (game: Game): string => {
  const end = new Date().toISOString().slice(0, 10);
  const start = new Date(Date.now() - YEAR).toISOString().slice(0, 10);
  return `${gameURL(game)}/insights/facets?${new URLSearchParams({ start, end, tz_offset: '0' })}`;
};

export function CountryPicker({ game, value, onChange, disabled, label = 'Countries' }: { game: Game; value: string[]; onChange: (next: string[]) => void; disabled?: boolean; label?: string }): ReactElement {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const button = useRef<HTMLButtonElement>(null);
  const facets = useRead<Facets>(open ? seenPath(game) : null);
  const seen = useMemo(() => (facets.data?.country ?? []).filter((item) => !UNKNOWN.has(item.value)).sort((a, b) => b.players - a.players), [facets.data]);
  const q = query.trim().toLowerCase();
  const matches = (code: string) => !q || code.toLowerCase() === q || countryName(code).toLowerCase().includes(q);
  const known = seen.filter((item) => matches(item.value));
  const seenCodes = new Set(seen.map((item) => item.value));
  const others = q || (!facets.isPending && !seen.length) ? COUNTRY_CODES.filter((code) => !seenCodes.has(code) && matches(code)).slice(0, 40) : [];
  // A chosen country pushes the button along; the list follows it (the popover places itself on a resize).
  useLayoutEffect(() => { if (open) window.dispatchEvent(new Event('resize')); }, [open, value.length]);
  const toggle = (code: string) => onChange(value.includes(code) ? value.filter((item) => item !== code) : [...value, code]);
  const row = (code: string, players?: number) => (
    <label key={code} className="opt">
      <input type="checkbox" className="cb-in" checked={value.includes(code)} onChange={() => toggle(code)} />
      <span className="ot">{countryName(code)}</span>
      <span className="oc">{players != null ? number(players) : code}</span>
    </label>
  );
  return (
    <div className="country-picker">
      <div className="choices" role="group" aria-label={`Chosen: ${label}`}>
        {value.map((code) => (
          <span key={code} className="token" title={code}>{countryName(code)}
            <button type="button" aria-label={`Remove ${countryName(code)}`} disabled={disabled} onClick={() => toggle(code)}><Ico name="close" size={10} /></button>
          </span>
        ))}
        <button ref={button} type="button" className="choice add" aria-haspopup="dialog" aria-expanded={open} disabled={disabled} onClick={() => { setQuery(''); setOpen(!open); }}>
          <Ico name="plus" size={12} />{value.length ? 'Add' : 'Choose countries'}
        </button>
      </div>
      <AnchoredPicker open={open} onClose={() => setOpen(false)} anchor={button} width={320} className="rule-picker">
        <div className="country-list">
          <label className="option-search"><Ico name="search" size={14} /><input type="search" autoFocus value={query} placeholder="Search countries" aria-label="Search countries" onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => { if (event.key !== 'Enter' || !q) return; const found = [...known.map((item) => item.value), ...others]; if (found.length === 1) toggle(found[0]!); }} /></label>
          <div className="pop-scroll" role="group" aria-label={label}>
            {facets.isPending && !facets.data ? <p className="option-empty">Loading countries…</p> : null}
            {known.length ? <><p className="country-group">Your players</p>{known.map((item) => row(item.value, item.players))}</> : null}
            {others.length ? <><p className="country-group">{seen.length ? 'No players yet' : 'All countries'}</p>{others.map((code) => row(code))}</> : null}
            {!facets.isPending && !known.length && !others.length ? <p className="option-empty">Nothing matches</p> : null}
          </div>
        </div>
      </AnchoredPicker>
    </div>
  );
}
