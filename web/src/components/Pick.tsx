// A button that opens the shared single-choice list, with search for catalog choices.
import { useCallback, useRef, useState, type ReactElement } from 'react';
import { Popover, SingleSelect } from '@avn/ui';
import { Ico } from '@/components/icons';
import { alphabeticalGroup, OptionList, type OptionItem } from './OptionList';
import { AnchoredPicker } from './AnchoredPicker';

/** More choices than this and a chooser gets a search field (R4.1). */
export const SEARCH_ABOVE = 7;

/** A popover wide enough for the longest label (about 8px a character plus the tick and padding), within 300 to 440px. */
export const pickerWidth = (labels: string[]): number => Math.min(440, Math.max(300, Math.max(0, ...labels.map((text) => text.length)) * 8 + 64));

export function Pick<T extends string>({ label, value, options, onChange, searchLabel, plain, className, field, disabled, groupBy = alphabeticalGroup }: {
  label: string; value: T; options: Array<{ value: T; label: string }>; onChange: (value: T) => void;
  searchLabel?: string; /** A fixed list in a form: the trigger shows only the choice (the field's label names it). Searchable once it has more than seven choices. */ plain?: boolean;
  className?: string; field?: string; disabled?: boolean;
  /** How a long list (over 12) is grouped; `null` keeps it flat. Letters by default. */
  groupBy?: ((item: OptionItem) => string) | null;
}): ReactElement {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const current = options.find((item) => item.value === value)?.label ?? value;
  const close = useCallback(() => setOpen(false), []);
  const choose = (next: T) => { setOpen(false); onChange(next); button.current?.focus({ preventScroll: true }); };
  const search = searchLabel ?? (plain && options.length > SEARCH_ABOVE ? `Search ${label.toLowerCase()}` : undefined);
  const items: OptionItem[] = options.map((item) => (item.label.length > 36 ? { ...item, hint: item.label } : item));
  if (search || plain) return (
    <div className={`rule-pick ${className ?? ''}`} onKeyDown={(event) => {
      if (event.key === 'Escape' && open) {
        event.stopPropagation();
        setOpen(false);
        button.current?.focus({ preventScroll: true });
      }
    }}>
      <button ref={button} type="button" className="select" data-field={field} aria-label={label} aria-haspopup="dialog" aria-expanded={open} disabled={disabled} onClick={() => setOpen((o) => !o)}>
        <span title={current}>{current}</span><Ico name="chevron" size={12} />
      </button>
      <AnchoredPicker open={open} onClose={close} anchor={button} width={pickerWidth(options.map((item) => item.label))} className="rule-picker">
        <div className="pop-scroll"><OptionList single rows={7} searchLabel={search} focusSearch={!!search} groupBy={groupBy ?? undefined} options={items} selected={[value]} onChange={([next]) => {
          const option = options.find((item) => item.value === next);
          if (option) choose(option.value);
        }} /></div>
      </AnchoredPicker>
    </div>
  );
  return (
    <>
      <button ref={button} type="button" className="select" aria-haspopup="listbox" aria-expanded={open} onClick={() => setOpen((o) => !o)}><span>{label}: {current}</span><Ico name="chevron" size={12} /></button>
      <Popover position="fixed" open={open} onClose={() => setOpen(false)} anchor={button} width={220}>
        <SingleSelect options={options} value={value} onChange={(next) => { setOpen(false); onChange(next); }} />
      </Popover>
    </>
  );
}
