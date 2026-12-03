// A "Label: value" button that opens the shared single-choice list: the site's dropdown for short choices.
import { useRef, useState, type ReactElement } from 'react';
import { Popover, SingleSelect } from '@avn/ui';
import { Ico } from '@/components/icons';

export function Pick<T extends string>({ label, value, options, onChange }: { label: string; value: T; options: Array<{ value: T; label: string }>; onChange: (value: T) => void }): ReactElement {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const current = options.find((item) => item.value === value)?.label ?? value;
  return (
    <>
      <button ref={button} type="button" className="select" aria-haspopup="listbox" aria-expanded={open} onClick={() => setOpen((o) => !o)}><span>{label}: {current}</span><Ico name="chevron" size={12} /></button>
      <Popover position="fixed" open={open} onClose={() => setOpen(false)} anchor={button} width={220}>
        <SingleSelect options={options} value={value} onChange={(next) => { setOpen(false); onChange(next); }} />
      </Popover>
    </>
  );
}
