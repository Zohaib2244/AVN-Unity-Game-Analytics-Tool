// Visibility and order for every Players column except the fixed Player identifier.
import { useCallback, useRef, useState, type ReactElement } from 'react';
import { AnchoredPicker } from '@/components/AnchoredPicker';
import { Ico } from '@/components/icons';
import { OptionList } from '@/components/OptionList';
import { columnLayout } from './columnLayout';

export function ColumnsMenu({ layout, onChange }: { layout: ReturnType<typeof columnLayout>; onChange: (shown: string[], order: string[]) => void }): ReactElement {
  const [open, setOpen] = useState(false);
  const close = useCallback(() => setOpen(false), []);
  const button = useRef<HTMLButtonElement>(null);
  const { choices, keys, defaults, order, shown } = layout;
  const changed = order.some((key, index) => key !== keys[index]) || shown.length !== defaults.length || defaults.some((key) => !shown.includes(key));
  const byKey = new Map(choices.map((choice) => [choice.key, choice]));
  const shownOrder = order.filter((key) => shown.includes(key));
  const hiddenOrder = order.filter((key) => !shown.includes(key));
  const move = (key: string, direction: -1 | 1) => {
    const index = order.indexOf(key);
    const neighbour = shownOrder[shownOrder.indexOf(key) + direction];
    if (neighbour == null) return;
    const other = order.indexOf(neighbour);
    const next = [...order];
    [next[index], next[other]] = [next[other]!, next[index]!];
    onChange(shown, next);
  };
  return (
    <>
      <button ref={button} type="button" className="btn players-columns" aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        <Ico name="sliders" size={14} /> Columns {changed ? <span aria-label="changed from the defaults">•</span> : null}
      </button>
      <AnchoredPicker open={open} onClose={close} anchor={button} width={320} className="display-pop players-columns-pop">
        <div className="pop-scroll display-menu">
          <div className="opt locked"><input type="checkbox" className="cb-in" checked disabled aria-label="Player is always shown" /><span className="ot">Player</span><span className="oc">always</span></div>
          <OptionList rows={7} searchLabel="Search columns" focusSearch groupBy={({ value }) => shown.includes(value) ? 'Shown columns' : 'Hidden columns'} options={[...shownOrder, ...hiddenOrder].map((key) => ({ value: key, label: byKey.get(key)!.label, hint: byKey.get(key)?.note }))} selected={shown}
            onChange={(values) => onChange(values, order)} actions={({ value, label }) => shown.includes(value) ? (
              <div className="column-move">
                <button type="button" className="icon-btn" aria-label={`Move ${label} up`} disabled={value === shownOrder[0]} onClick={() => move(value, -1)}><Ico name="chevron" size={15} /></button>
                <button type="button" className="icon-btn" aria-label={`Move ${label} down`} disabled={value === shownOrder[shownOrder.length - 1]} onClick={() => move(value, 1)}><Ico name="chevron" size={15} /></button>
              </div>
            ) : null} />
        </div>
        <div className="pop-foot">
          <button type="button" className="filter-clear" disabled={!changed} onClick={() => onChange(defaults, keys)}>Reset</button>
        </div>
      </AnchoredPicker>
    </>
  );
}
