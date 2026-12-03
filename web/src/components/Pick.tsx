// A button that opens the shared single-choice list, with search for catalog choices.
import { useCallback, useRef, useState, type ReactElement } from 'react';
import { Popover, SingleSelect } from '@avn/ui';
import { Ico } from '@/components/icons';
import { alphabeticalGroup, OptionList } from './OptionList';
import { AnchoredPicker } from './AnchoredPicker';

export function Pick<T extends string>({ label, value, options, onChange, searchLabel, className, field, disabled }: {
  label: string; value: T; options: Array<{ value: T; label: string }>; onChange: (value: T) => void;
  searchLabel?: string; className?: string; field?: string; disabled?: boolean;
}): ReactElement {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const current = options.find((item) => item.value === value)?.label ?? value;
  const close = useCallback(() => setOpen(false), []);
  const choose = (next: T) => { setOpen(false); onChange(next); button.current?.focus({ preventScroll: true }); };
  if (searchLabel) return (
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
      <AnchoredPicker open={open} onClose={close} anchor={button} width={300} className="rule-picker">
        <div className="pop-scroll"><OptionList single rows={7} searchLabel={searchLabel} focusSearch groupBy={alphabeticalGroup} options={options} selected={[value]} onChange={([next]) => {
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
