// The one editor for "an event, optionally with a parameter test": RuleFields is the row (event, parameter,
// comparison, value) and RuleList a list of them. Funnel steps, player conditions and columns, group
// behaviours, outcomes and exclusions all use it, so they offer the same choices (lib/conditions.ts) and
// behave the same: picking an event clears the test, picking a parameter starts at "any value".
//
//   <RuleList rules={…} catalog={…} blank={catalog => rule} onChange={rules => …}
//             before={(rule, set) => <select … onChange={e => set({ does: e.target.value })} />} />
//
//   rules    the array being edited (each rule: {event, param, op, value, …}); `onChange` gets the next one
//   catalog  {events: [{name, params: [{key, values}]}]} from /insights/catalog
//   before/  extra controls drawn before / after the event fields; they change the rule through `set(patch)`
//   after    (a number field should pass a number: `set({ min_times: Number(value) || 1 })`)
import { useId, type ReactElement, type ReactNode } from 'react';
import { RULE_OPS, valuelessOp } from '@/lib/conditions';
import type { Catalog, CatalogEvent, EventRule } from '@/lib/types';
import { Ico } from '@/components/icons';
import { Pick } from './Pick';

export type RuleSetter<T> = (patch: Partial<T>) => void;
export type RuleListProps<T extends EventRule> = {
  rules: T[];
  catalog: Catalog;
  blank: (catalog: Catalog) => T;
  onChange: (rules: T[]) => void;
  before?: (rule: T, index: number, set: RuleSetter<T>, catalog: Catalog) => ReactNode;
  after?: (rule: T, index: number, set: RuleSetter<T>, catalog: Catalog) => ReactNode;
  opLabels?: Record<string, string>;
  allowedOps?: string[];
  needTags?: boolean;
  addLabel?: string;
  empty?: string;
};

/** Keep the chosen value listed even when the catalog no longer has it. */
function ruleOptions(items: string[], chosen: string, blank?: string): Array<{ value: string; label: string }> {
  const list = items.includes(chosen) || !chosen ? items : [chosen, ...items];
  return [
    ...(blank === undefined ? [] : [{ value: '', label: blank }]),
    ...list.map((item) => ({ value: item, label: item })),
  ];
}

export const paramKeys = (event: CatalogEvent | undefined): string[] => (event?.params || []).map((param) => param.key);

/** The event, parameter, condition and value fields of one rule. */
export function RuleFields<T extends EventRule>({ rule, catalog, set, listId, name = '', fixed = false, paramOnly = false, paramBlank, opLabels, allowedOps, needTags }: { rule: T; catalog: Catalog; set: RuleSetter<T>; listId: string; /** A prefix for the fields' accessible names ("Step 2 "). */ name?: string; /** Keep all four fields in place (disabled when they do not apply), for rows laid out as a table. */ fixed?: boolean; /** Only the parameter test: the event is chosen elsewhere (the column editor's first step). */ paramOnly?: boolean; /** The parameter field's empty choice. */ paramBlank?: string; /** Plain language labels for the shared operator choices. */ opLabels?: Record<string, string>; allowedOps?: string[]; needTags?: boolean }): ReactElement {
  const event = catalog.events.find((item) => item.name === rule.event);
  const values = event?.params.find((param) => param.key === rule.param)?.values || [];
  const needsValue = !!rule.param && !valuelessOp(rule.op || 'eq');
  const noEvents = !catalog.events.length && !rule.event;
  return (
    <>
      {paramOnly ? null : <>{needTags ? <span className="need required aud-condition-need">Required</span> : null}<Pick className="rule-event" field="event" label={name ? `${name}event` : 'Event'} value={rule.event} searchLabel="Search events" disabled={noEvents}
        options={ruleOptions(catalog.events.map((item) => item.name), rule.event, rule.event ? undefined : noEvents ? 'No events in these days' : 'Pick an event…')}
        onChange={(event) => { if (event) set({ event, param: '', op: 'eq', value: '', ...('of' in rule ? { of: '' } : {}) } as Partial<T>); }} /> </>}
      {needTags ? <span className="need optional aud-condition-need">Optional</span> : null}
      <Pick className="rule-param" field="param" label={name ? `${name}parameter` : 'Only when this parameter…'} value={rule.param} searchLabel="Search parameters" disabled={!event?.params.length && !rule.param}
        options={ruleOptions(paramKeys(event), rule.param, paramBlank ?? (fixed ? 'Any parameters' : '+ only when a parameter…'))}
        onChange={(param) => set(param ? { param, op: allowedOps?.[0] ?? 'exists', value: '' } as Partial<T> : { param: '', op: 'eq', value: '' } as Partial<T>)} />
      {rule.param || fixed ? (
        <select className="rule-op" data-field="op" aria-label={name ? `${name}condition` : 'Condition'} disabled={!rule.param} value={rule.op || 'eq'} onChange={(e) => set((valuelessOp(e.target.value) ? { op: e.target.value, value: '' } : { op: e.target.value }) as Partial<T>)}>
          {RULE_OPS.filter(([key]) => !allowedOps || allowedOps.includes(key)).map(([key, label]) => <option key={key} value={key}>{opLabels?.[key] ?? label}</option>)}
        </select>
      ) : null}
      {needsValue || fixed ? (
        <>
          <input className="rule-value" data-field="value" aria-label={name ? `${name}value` : 'Value'} placeholder={needsValue ? 'value' : '—'} disabled={!needsValue} value={rule.value || ''} list={listId} onChange={(e) => set({ value: e.target.value } as Partial<T>)} />
          <datalist id={listId}>{values.slice(0, 40).map((value) => <option key={value} value={value} />)}</datalist>
        </>
      ) : null}
    </>
  );
}

export function RuleList<T extends EventRule>({ rules, catalog, blank, onChange, before, after, opLabels, allowedOps, needTags, addLabel = 'Add', empty = '' }: RuleListProps<T>): ReactElement {
  const id = useId();
  const setAt = (index: number): RuleSetter<T> => (patch) => onChange(rules.map((rule, position) => (position === index ? { ...rule, ...patch } : rule)));
  return (
    <div className="rule-list">
      {rules.length ? rules.map((rule, index) => {
        const set = setAt(index);
        return (
          <div className="rule-row" key={index} data-rule={index}>
            {before?.(rule, index, set, catalog)}
            <RuleFields rule={rule} catalog={catalog} set={set} listId={`${id}-values-${index}`} opLabels={opLabels} allowedOps={allowedOps} needTags={needTags} />
            {after?.(rule, index, set, catalog)}
            <button type="button" className="icon-button rule-remove" aria-label="Remove this rule" title="Remove" onClick={() => onChange(rules.filter((_, position) => position !== index))}><Ico name="close" size={14} /></button>
          </div>
        );
      }) : <p className="help">{empty}</p>}
      <button type="button" className="button small-button" onClick={() => onChange([...rules, blank(catalog)])}><Ico name="plus" size={13} /> {addLabel}</button>
    </div>
  );
}
