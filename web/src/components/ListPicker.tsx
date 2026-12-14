// Several things chosen from a searchable list: the chosen ones as tags, the list behind one button.
import { useLayoutEffect, useRef, useState, type ReactElement } from 'react';
import { Ico } from './icons';
import { AnchoredPicker } from './AnchoredPicker';
import { OptionList, type OptionItem } from './OptionList';

export function ListPicker({ label, add, searchLabel, value, options, onChange }: { label: string; add: string; searchLabel: string; value: string[]; options: OptionItem[]; onChange: (next: string[]) => void }): ReactElement {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => { if (open) window.dispatchEvent(new Event('resize')); }, [open, value.length]);
  return (
    <div className="list-picker">
      <div className="choices" role="group" aria-label={`Chosen: ${label}`}>
        {value.map((key) => {
          const item = options.find((option) => option.value === key);
          return (
            <span key={key} className="token" title={item?.hint}>{item?.label ?? key}
              <button type="button" aria-label={`Remove ${item?.label ?? key}`} onClick={() => onChange(value.filter((other) => other !== key))}><Ico name="close" size={10} /></button>
            </span>
          );
        })}
        <button ref={button} type="button" className="choice add" aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(!open)}><Ico name="plus" size={12} />{value.length ? 'Add' : add}</button>
      </div>
      <AnchoredPicker open={open} onClose={() => setOpen(false)} anchor={button} width={320} className="rule-picker">
        <div className="pop-scroll"><OptionList rows={8} searchLabel={searchLabel} focusSearch options={options} selected={value} onChange={onChange} /></div>
      </AnchoredPicker>
    </div>
  );
}
