import { useState, type ReactElement } from 'react';
import { Button, MultiSelect } from '@avn/ui';
import { number } from '@/lib/format';
import { Ico } from './icons';

type Option = { value: string; label: string };

export function AccessPicker({ label, searchLabel, options, chosen, onChange }: {
  label: string;
  searchLabel: string;
  options: Option[];
  chosen: string[];
  onChange: (chosen: string[]) => void;
}): ReactElement {
  const [search, setSearch] = useState('');
  const needle = search.trim().toLowerCase();
  const visible = options.filter((option) => option.label.toLowerCase().includes(needle));
  const selected = new Set(chosen);
  return (
    <div className="access-picker">
      <div className="access-picker-tools">
        <div className="search"><Ico name="search" size={16} /><input type="search" aria-label={searchLabel} placeholder={`${searchLabel}…`} value={search} onChange={(event) => setSearch(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter') event.preventDefault(); }} /></div>
        <div className="quiet-actions">
          <span className="muted small" role="status">{number(chosen.length)} selected</span>
          <Button variant="ghost" size="sm" disabled={!visible.some((option) => !selected.has(option.value))} onClick={() => onChange([...new Set([...chosen, ...visible.map((option) => option.value)])])}>Select all</Button>
          <Button variant="ghost" size="sm" disabled={!chosen.length} onClick={() => onChange([])}>Clear</Button>
        </div>
      </div>
      {visible.length ? <MultiSelect groups={[{ label, options: visible }]} value={{ [label]: chosen }} onChange={(_, values) => onChange(values)} /> : <p className="help">No matches.</p>}
    </div>
  );
}
