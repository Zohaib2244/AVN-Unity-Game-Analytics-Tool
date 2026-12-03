// The Players page's added columns, built like its "Players who + Add" groups: each column is a chip beside the
// Columns menu (click to edit, × to remove), and "Add column" opens a popover with three guided steps: the
// event, optionally narrowed by parameter tests (the shared RuleFields), and what to show for each player.
// A one-line summary says the column in plain words the whole time.
import { useCallback, useEffect, useId, useRef, useState, type ReactElement } from 'react';
import { Segmented } from '@avn/ui';
import { AnchoredPicker } from '@/components/AnchoredPicker';
import { Ico } from '@/components/icons';
import { RuleFields, paramKeys } from '@/components/EventRule';
import { alphabeticalGroup, OptionList } from '@/components/OptionList';
import { number } from '@/lib/format';
import type { Catalog, EventRule, MetricAgg, RuleTest } from '@/lib/types';
import type { AddedColumn } from './columnLayout';
import { MAX_METRICS, SHOW_CHOICES, VALUE_CHOICES, isValueAgg, metricLabel, metricSentence, needsOf, ruleTests } from './rules';

const STEPS = ['Event', 'Only when', 'Show'] as const;
const MAX_TESTS = 5; // the rule's own test and up to four more (PlayerMetric.tests)
const blank = (event = ''): EventRule => ({ event, param: '', op: 'eq', value: '', agg: 'count', of: '', label: '' });

/** The parameter a column shows or compares when none was picked: the first one the narrowing doesn't already fix. */
function defaultOf(rule: EventRule, catalog: Catalog): string {
  const keys = paramKeys(catalog.events.find((item) => item.name === rule.event));
  const tested = new Set(ruleTests(rule).map((test) => test.param));
  return keys.find((key) => !tested.has(key)) ?? keys[0] ?? '';
}

/** The chips and "Add column", with the editor popover. */
export function CustomColumns({ metrics, catalog, onSave, onRemove }: { metrics: AddedColumn[]; catalog: Catalog; onSave: (rule: EventRule, key?: string) => void; onRemove: (key: string) => void }): ReactElement {
  const [editing, setEditing] = useState<string | null>(null);
  const anchor = useRef<HTMLElement | null>(null);
  const addButton = useRef<HTMLButtonElement>(null);
  const full = metrics.length >= MAX_METRICS;
  const metric = metrics.find((item) => item._columnId === editing);
  const dismiss = useCallback(() => setEditing(null), []);
  const close = () => { setEditing(null); anchor.current?.focus({ preventScroll: true }); };
  const save = (rule: EventRule) => {
    onSave(rule, metric?._columnId);
    close();
  };
  return (
    <>
      <button ref={addButton} type="button" className="btn col-add" disabled={full} title={full ? `At most ${MAX_METRICS} added columns` : 'Add column'} aria-haspopup="dialog" aria-expanded={editing === 'new'} onClick={() => { anchor.current = addButton.current; setEditing(editing === 'new' ? null : 'new'); }}>
        <Ico name="plus" size={13} /> Add column
      </button>
      {metrics.length ? (
        <div className="col-chips" role="group" aria-label="Added columns">
          {metrics.map((metric) => {
            const label = metricLabel(metric);
            const key = metric._columnId;
            return (
              <span key={key} className={`gchip${editing === key ? ' on' : ''}`}>
                <button type="button" className="gchip-open" title={metricSentence(metric)} aria-haspopup="dialog" aria-expanded={editing === key} onClick={(event) => { anchor.current = event.currentTarget; setEditing(editing === key ? null : key); }}>{label}</button>
                <button type="button" className="gchip-x" aria-label={`Remove the column “${label}”`} onClick={() => onRemove(key)}><Ico name="close" size={11} /></button>
              </span>
            );
          })}
        </div>
      ) : null}
      <AnchoredPicker open={editing === 'new' || !!metric} onClose={dismiss} anchor={anchor} width={360} className="col-edit-pop">
        {editing === 'new' || metric ? <ColumnEditor key={editing} initial={metric ?? null} catalog={catalog} onSave={save} /> : null}
      </AnchoredPicker>
    </>
  );
}

function ColumnEditor({ initial, catalog, onSave }: { initial: EventRule | null; catalog: Catalog; onSave: (rule: EventRule) => void }): ReactElement {
  const id = useId();
  const initializeShow = (rule: EventRule): EventRule => needsOf(rule.agg) && !rule.of ? { ...rule, of: defaultOf(rule, catalog) } : rule;
  const [draft, setDraft] = useState<EventRule>(() => (initial ? initializeShow({ ...blank(), ...initial }) : blank()));
  const [step, setStep] = useState<0 | 1 | 2>(initial ? 2 : 0);
  const body = useRef<HTMLDivElement>(null);
  const [showSummary, setShowSummary] = useState(false);
  useEffect(() => { if (body.current) body.current.scrollTop = 0; }, [step]);
  const agg = draft.agg || 'count';
  const event = catalog.events.find((item) => item.name === draft.event);
  const tests = draft.tests || [];
  const ready = !!draft.event && (!needsOf(agg) || !!draft.of);
  const set = (patch: Partial<EventRule>) => setDraft((current) => ({ ...current, ...patch }));
  const goTo = (next: 0 | 1 | 2) => {
    if (next === 2) setDraft(initializeShow);
    setShowSummary(false);
    setStep(next);
  };
  const pickEvent = (name: string) => { setDraft((current) => (current.event === name ? current : { ...blank(name), agg: current.agg, label: current.label })); goTo(1); };
  const setTest = (index: number, patch: Partial<RuleTest>) => set({ tests: tests.map((test, at) => (at === index ? { ...test, ...patch } : test)) });
  const show = (next: MetricAgg) => set({ agg: next, of: needsOf(next) ? draft.of || defaultOf(draft, catalog) : '' });
  const finish = () => onSave({ ...draft, of: needsOf(agg) ? draft.of : '', label: (draft.label || '').trim(), tests: draft.param ? tests.filter((test) => test.param) : [] });
  const summary = draft.event ? metricSentence(draft) : 'Pick the event the column reads.';

  return (
    <>
      <div ref={body} className="pop-scroll col-editor">
        <ol className="col-steps" aria-label="Steps">
          {STEPS.map((name, index) => (
            <li key={name}>
              <button type="button" aria-current={step === index ? 'step' : undefined} disabled={index > 0 && !draft.event} onClick={() => goTo(index as 0 | 1 | 2)}><span className="col-step-n">{index + 1}</span>{name}</button>
            </li>
          ))}
        </ol>

        {step === 0 ? (
          catalog.events.length
            ? <OptionList single rows={7} searchLabel="Search events" focusSearch groupBy={alphabeticalGroup} options={catalog.events.map((item) => ({ value: item.name, label: item.name, count: number(item.count) }))} selected={draft.event ? [draft.event] : []} onChange={(values) => values[0] && pickEvent(values[0])} />
            : <p className="small muted">No events in these days.</p>
        ) : null}

        {step === 1 ? (
          <div className="chip-event col-narrow">
            <div className="rule-row"><RuleFields paramOnly rule={draft} catalog={catalog} set={(patch) => set({ ...patch, ...(patch.param === '' ? { tests: [] } : {}) })} listId={`${id}-v0`} name="Only when " paramBlank="Every one of its events" /></div>
            {draft.param ? tests.map((test, index) => (
              <div key={index} className="col-test">
                <span className="col-and">and</span>
                <div className="rule-row"><RuleFields paramOnly rule={{ event: draft.event, ...test }} catalog={catalog} set={(patch) => setTest(index, patch)} listId={`${id}-v${index + 1}`} name={`And ${index + 1} `} paramBlank="Pick a parameter…" /></div>
                <button type="button" className="icon-button" aria-label="Remove this test" title="Remove" onClick={() => set({ tests: tests.filter((_, at) => at !== index) })}><Ico name="close" size={13} /></button>
              </div>
            )) : null}
            {draft.param && tests.length < MAX_TESTS - 1 ? <button type="button" className="btn sm ghost col-more" onClick={() => set({ tests: [...tests, { param: '', op: 'eq', value: '' }] })}><Ico name="plus" size={12} /> And another parameter</button> : null}
          </div>
        ) : null}

        {step === 2 ? (
          <div className="col-show">
            <div className="col-kinds" role="group" aria-label="What to show">
              {SHOW_CHOICES.map(([value, label]) => {
                const on = isValueAgg(value) ? isValueAgg(agg) : agg === value;
                return <button key={value} type="button" aria-pressed={on} onClick={() => { if (!on) show(value); }}>{label}</button>;
              })}
            </div>
            {needsOf(agg) ? (
              <div className="col-field">
                <span className="eyebrow">{isValueAgg(agg) ? 'Of this parameter' : 'Of this number'}</span>
                <OptionList single rows={5} searchLabel="Search parameters" focusSearch={(event?.params.length ?? 0) > 7} groupBy={alphabeticalGroup} empty="This event sends no parameters" options={paramKeys(event).map((key) => ({ value: key, label: key }))} selected={draft.of ? [draft.of] : []} onChange={(values) => values[0] && set({ of: values[0] })} />
              </div>
            ) : null}
            {isValueAgg(agg) ? <Segmented<MetricAgg> label="Which value" value={agg} onChange={(value) => set({ agg: value })} options={VALUE_CHOICES.map(([value, label]) => ({ value, label }))} /> : null}
            <label className="col-name">Column name<input value={draft.label || ''} maxLength={80} placeholder={metricLabel({ ...draft, label: '' })} onChange={(e) => set({ label: e.target.value })} /></label>
          </div>
        ) : null}
      </div>
      <div className="col-summary" aria-live="polite">
        {draft.event ? <button type="button" aria-label={showSummary ? 'Hide column summary' : `Column summary: ${summary}`} aria-expanded={showSummary} aria-controls={`${id}-summary`} onClick={() => setShowSummary((open) => !open)}><span>{showSummary ? 'Column summary' : summary}</span><Ico name="chevron" size={13} /></button> : <span>{summary}</span>}
        <p id={`${id}-summary`} hidden={!showSummary}>{showSummary ? summary : null}</p>
      </div>
      <div className="pop-foot">
        {step > 0 ? <button type="button" className="btn ghost" onClick={() => goTo((step - 1) as 0 | 1)}>Back</button> : <span />}
        <span className="col-foot-end">
          {step < 2 && draft.event ? <button type="button" className={`btn${initial ? '' : ' primary'}`} onClick={() => goTo(step === 0 ? 1 : 2)}>Next</button> : null}
          {initial || step === 2 ? <button type="button" className="btn primary" disabled={!ready} onClick={finish}>{initial ? 'Save column' : 'Add column'}</button> : null}
        </span>
      </div>
    </>
  );
}
