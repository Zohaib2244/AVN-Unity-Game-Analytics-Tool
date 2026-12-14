// A searchable list of checkbox rows: the one list the Filters menu and the Levels Display menu share.
// Its height is a whole number of rows (it snaps to them), so no row is ever cut off at the top or bottom.
// A row can be "out": ticked to leave something out (struck through), as in "everything except".
import { useEffect, useId, useMemo, useRef, useState, type ReactElement, type ReactNode } from 'react';
import { Ico } from './icons';

export type OptionItem = { value: string; label: string; count?: number | string; hint?: string; disabled?: boolean; /** A small warning tag after the label (the hint says why). */ flag?: string };

export const alphabeticalGroup = (item: OptionItem): string => item.label[0]?.toUpperCase() || 'Other';

export function OptionList({ options, selected, onChange, out = false, single = false, searchLabel, focusSearch = false, groupBy, actions, rows = 6, empty = 'Nothing matches' }: {
  options: OptionItem[];
  selected: string[];
  onChange: (values: string[]) => void;
  /** Ticks mean "leave out": struck through and in the warning colour. */
  out?: boolean;
  single?: boolean;
  /** Shows a search box with this label when there is more than a screenful. */
  searchLabel?: string;
  focusSearch?: boolean;
  groupBy?: (item: OptionItem) => string;
  actions?: (item: OptionItem) => ReactNode;
  rows?: number;
  empty?: string;
}): ReactElement {
  const name = useId();
  const search = useRef<HTMLInputElement>(null);
  const first = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState('');
  const showSearch = !!searchLabel && (focusSearch || options.length > rows);
  useEffect(() => { if (focusSearch) (search.current ?? first.current)?.focus({ preventScroll: true }); }, [focusSearch]);
  const q = query.trim().toLowerCase();
  const shown = useMemo(() => { return q ? options.filter((item) => item.label.toLowerCase().includes(q) || item.value.toLowerCase().includes(q)) : options; }, [options, q]);
  const groups = useMemo(() => {
    const result = new Map<string, OptionItem[]>();
    if (!groupBy || options.length <= 12) return result;
    for (const item of shown) {
      const key = groupBy(item);
      const group = result.get(key);
      if (group) group.push(item);
      else result.set(key, [item]);
    }
    return result;
  }, [groupBy, options.length, shown]);
  const toggle = (value: string, on: boolean) => onChange(on ? single ? [value] : [...selected, value] : selected.filter((item) => item !== value));
  const row = (item: OptionItem) => {
    const on = selected.includes(item.value);
    const label = (
      <label key={item.value} className={`opt${out && on ? ' out' : ''}`} title={item.hint}>
        <input ref={item === shown[0] ? first : undefined} type={single ? 'radio' : 'checkbox'} name={single ? name : undefined} className="cb-in" checked={on} disabled={item.disabled} onChange={(event) => toggle(item.value, event.target.checked)} />
        <span className="ot">{item.label}{item.flag ? <span className="opt-flag">{item.flag}</span> : null}</span>
        {item.count != null ? <span className="oc">{item.count}</span> : null}
      </label>
    );
    return actions ? <div key={item.value} className="option-action-row">{label}{actions(item)}</div> : label;
  };
  return (
    <div className="option-list-wrap" style={{ '--rows': Math.min(rows, Math.max(shown.length + groups.size, 1)) } as React.CSSProperties}>
      {showSearch ? (
        <label className="option-search"><Ico name="search" size={14} /><input ref={search} type="search" value={query} placeholder={searchLabel} aria-label={searchLabel} onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== 'Enter') return;
            // Never the surrounding form's submit; with one match left, Enter ticks it.
            event.preventDefault();
            const only = shown.length === 1 ? shown[0]! : null;
            if (only && !only.disabled && q) toggle(only.value, single || !selected.includes(only.value));
          }} /></label>
      ) : null}
      <div className="option-list" role="group">
        {groups.size ? [...groups].map(([label, items]) => (
          <details key={`${label}:${query}`} className="option-group" open>
            <summary>{label}</summary>
            {items.map(row)}
          </details>
        )) : shown.length ? shown.map(row) : <p className="option-empty">{empty}</p>}
      </div>
    </div>
  );
}
