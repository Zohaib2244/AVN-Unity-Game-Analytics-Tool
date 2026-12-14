// The parts every side panel is built from: a bounded section that says whether it has to be filled in,
// conditions you add one at a time (so an empty form asks for nothing), and pills and tags in place of
// rows of checkboxes.
import { useRef, useState, type ReactElement, type ReactNode } from 'react';
import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { Ico } from './icons';
import { OptionList } from './OptionList';
import { AnchoredPicker } from './AnchoredPicker';

/** `value` while the panel is open; its last value while the panel slides away, so nothing changes under it. */
export function useKept<T>(value: T, open: boolean): T {
  const kept = useRef(value);
  if (open) kept.current = value;
  return kept.current;
}

/** Fades and rises its content in whenever `id` changes: tab panels and detail panes. */
export function Swap({ id, children, className }: { id: string; children: ReactNode; className?: string }): ReactElement {
  const reduce = useReducedMotion();
  return (
    <motion.div key={id} className={className} initial={reduce ? false : { opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.22, ease: [0.2, 0.8, 0.2, 1] }}>
      {children}
    </motion.div>
  );
}

export type Need = 'required' | 'optional';
export function NeedTag({ need }: { need: Need }): ReactElement {
  return <span className={`need ${need}`}>{need === 'required' ? 'Required' : 'Optional'}</span>;
}

/** One boxed part of a form. A `fold` section opens and closes, and says what is in it while closed. */
export function Section({ title, need, fold = false, summary, startOpen = false, children }: {
  title: string; need?: Need; fold?: boolean; summary?: string; startOpen?: boolean; children: ReactNode;
}): ReactElement {
  const [open, setOpen] = useState(!fold || startOpen);
  const reduce = useReducedMotion();
  const heading = <><span className="form-section-title">{title}</span>{need ? <NeedTag need={need} /> : null}</>;
  return (
    <section className={`form-section${open ? ' open' : ''}`} aria-label={title}>
      {fold ? (
        <button type="button" className="form-section-head" aria-expanded={open} onClick={() => setOpen(!open)}>
          {heading}
          {!open && summary ? <span className="form-section-summary">{summary}</span> : null}
          <Ico name="chevron" size={13} className="form-section-arrow" />
        </button>
      ) : <div className="form-section-head">{heading}</div>}
      {open ? (
        <motion.div className="form-section-body" initial={reduce || !fold ? false : { opacity: 0, y: -4 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.18 }}>
          {children}
        </motion.div>
      ) : null}
    </section>
  );
}

/** Choices as pills: pressed ones are chosen. `single` keeps at most one. */
export function Chips<T extends string>({ label, options, selected, onChange, single = false, disabled }: {
  label: string; options: ReadonlyArray<{ value: T; label: string }>; selected: readonly T[]; onChange: (next: T[]) => void; single?: boolean; disabled?: boolean;
}): ReactElement {
  return (
    <div className="choices" role="group" aria-label={label}>
      {options.map((option) => {
        const on = selected.includes(option.value);
        return (
          <button key={option.value} type="button" className="choice" aria-pressed={on} disabled={disabled}
            onClick={() => onChange(single ? [option.value] : on ? selected.filter((item) => item !== option.value) : [...selected, option.value])}>
            {on ? <Ico name="check" size={12} /> : null}{option.label}
          </button>
        );
      })}
    </div>
  );
}

/** Words typed one at a time, each shown as a removable tag (media sources, campaigns, allowed numbers). */
export function TagsInput({ id, value, onChange, placeholder, disabled }: { id: string; value: string[]; onChange: (next: string[]) => void; placeholder?: string; disabled?: boolean }): ReactElement {
  const [text, setText] = useState('');
  const add = (raw: string) => {
    const next = raw.split(',').map((item) => item.trim()).filter((item) => item && !value.includes(item));
    if (next.length) onChange([...value, ...next]);
    setText('');
  };
  return (
    <div className="tags-input">
      {value.map((item) => (
        <span key={item} className="token">{item}
          <button type="button" aria-label={`Remove ${item}`} disabled={disabled} onClick={() => onChange(value.filter((other) => other !== item))}><Ico name="close" size={10} /></button>
        </span>
      ))}
      <input id={id} value={text} disabled={disabled} placeholder={value.length ? '' : placeholder}
        onChange={(event) => (event.target.value.includes(',') ? add(event.target.value) : setText(event.target.value))}
        onBlur={() => add(text)}
        onKeyDown={(event) => {
          if (event.key === 'Enter') { event.preventDefault(); add(text); }
          if (event.key === 'Backspace' && !text && value.length) onChange(value.slice(0, -1));
        }} />
    </div>
  );
}

export type ConditionKind<T extends string> = { id: T; label: string; group: string };

/** Conditions added one at a time, each in its own box. Nothing added means everyone. */
export function Conditions<T extends string>({ kinds, active, onAdd, onRemove, render, empty, disabled }: {
  kinds: ReadonlyArray<ConditionKind<T>>; active: T[]; onAdd: (id: T) => void; onRemove: (id: T) => void; render: (id: T) => ReactNode; empty: string; disabled?: boolean;
}): ReactElement {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const reduce = useReducedMotion();
  const left = kinds.filter((kind) => !active.includes(kind.id));
  return (
    <div className="conditions">
      {active.length ? null : <p className="conditions-empty">{empty}</p>}
      <AnimatePresence initial={false}>
        {active.map((id) => {
          const label = kinds.find((kind) => kind.id === id)!.label;
          return (
            <motion.div key={id} layout={!reduce} className="condition" role="group" aria-label={label}
              initial={reduce ? false : { opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }} transition={{ duration: 0.18 }}>
              <div className="condition-head">
                <span>{label}</span>
                <button type="button" className="condition-remove" aria-label={`Remove condition: ${label}`} disabled={disabled} onClick={() => onRemove(id)}><Ico name="close" size={12} /></button>
              </div>
              {render(id)}
            </motion.div>
          );
        })}
      </AnimatePresence>
      {left.length && !disabled ? (
        <>
          <button ref={button} type="button" className="btn condition-add" aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(!open)}><Ico name="plus" size={13} /> Add condition</button>
          <AnchoredPicker open={open} onClose={() => setOpen(false)} anchor={button} width={300} className="rule-picker">
            <div className="pop-scroll">
              <OptionList single rows={9} searchLabel="Search conditions" focusSearch options={left.map((kind) => ({ value: kind.id, label: kind.label }))}
                groupBy={(item) => kinds.find((kind) => kind.id === item.value)!.group} selected={[]}
                onChange={([next]) => { if (next) { onAdd(next as T); setOpen(false); } }} />
            </div>
          </AnchoredPicker>
        </>
      ) : null}
    </div>
  );
}
