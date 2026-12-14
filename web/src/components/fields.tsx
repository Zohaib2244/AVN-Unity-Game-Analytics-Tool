// Inputs for a variable's value and for who an override or audience is for, shared by those panels.
import type { ReactElement } from 'react';
import { Pick } from '@/components/Pick';
import { Chips } from '@/components/panels';
import type { VarType } from '@/pages/experiments/types';

export const PLATFORMS = [{ value: 'android', label: 'Android' }, { value: 'ios', label: 'iOS' }] as const;
export const BOOLS = [{ value: 'true', label: 'True' }, { value: 'false', label: 'False' }] as const;

/** A value of one type: true or false as two pills, a short set of allowed values as pills, else a box. */
export function ValueInput({ id, type, value, onChange, allowed, disabled, label = 'Value' }: { id: string; type: VarType; value: string; onChange: (text: string) => void; allowed?: unknown[] | null; disabled?: boolean; label?: string }): ReactElement {
  if (type === 'bool') return <Chips single label={label} disabled={disabled} options={BOOLS} selected={value === 'true' || value === 'false' ? [value] : []} onChange={([next]) => onChange(next ?? '')} />;
  if (allowed?.length) {
    const options = allowed.map((item) => ({ value: String(item), label: String(item) }));
    if (options.length <= 7) return <Chips single label={label} disabled={disabled} options={options} selected={value ? [value] : []} onChange={([next]) => onChange(next ?? '')} />;
    return <Pick label={label} field={id} value={value} disabled={disabled} searchLabel="Search values" options={[{ value: '', label: 'Choose…' }, ...options]} onChange={onChange} />;
  }
  if (type === 'json') return <textarea id={id} aria-label={label} className="xp-json" value={value} disabled={disabled} spellCheck={false} onChange={(event) => onChange(event.target.value)} />;
  return <input id={id} aria-label={label} value={value} disabled={disabled} spellCheck={false} inputMode={type === 'int' || type === 'float' ? 'decimal' : undefined} onChange={(event) => onChange(event.target.value)} />;
}

/** Two app versions: the oldest and newest the rule covers. */
export function VersionRange({ id, min, max, onChange }: { id: string; min: string; max: string; onChange: (min: string, max: string) => void }): ReactElement {
  return (
    <div className="between">
      <input id={`${id}-min`} aria-label="From version" placeholder="From, e.g. 1.4.0" value={min} onChange={(event) => onChange(event.target.value, max)} />
      <span aria-hidden="true">to</span>
      <input id={`${id}-max`} aria-label="Up to version" placeholder="Up to (any)" value={max} onChange={(event) => onChange(min, event.target.value)} />
    </div>
  );
}
