// Four steps for creating or editing a draft, with planning available from the goal step.
import { useRef, useState, type ReactElement } from 'react';
import { Button, Tag } from '@avn/ui';
import { errorMessage, useRead, write } from '@/api';
import { number } from '@/lib/format';
import type { Game } from '@/lib/types';
import { LoadError, Spinner, useNotify } from '@/components/feedback';
import { Field, FormError } from '@/components/forms';
import { ListPicker } from '@/components/ListPicker';
import { Pick } from '@/components/Pick';
import { GOAL_METRICS, METRIC_NAMES, metricGroup, metricLabel, onlyBuyers, serverMessage, valueText, whoWords } from '../experiments/model';
import { ValueInput } from '@/components/fields';
import { Chips, Section } from '@/components/panels';
import { Switch } from '../experimental/parts';
import { Facts, testsPath, useConfig, useDebounced, useRoles } from '../experiments/parts';
import type { Audience, ExperimentDetail, ExperimentList, MetricName, Plan, Variable } from '../experiments/types';
import { useQueue } from './Queue';
import { STEPS, addVariant, blankDraft, draftFromTest, firstError, stepError, testBody, type TestDraft } from './model';

type Props = { game: Game; variables: Variable[]; audiences: Audience[]; editing: ExperimentDetail | null; onSaved: (id: string) => void; onCancel: () => void };

export function NewTest({ game, variables, audiences, editing, onSaved, onCancel }: Props): ReactElement {
  const { toast, toastError } = useNotify();
  const [draft, setDraft] = useState<TestDraft>(() => (editing ? draftFromTest(editing, variables) : blankDraft()));
  const [step, setStep] = useState(0);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const { lead } = useRoles();
  const { add } = useQueue(game);
  const update = (patch: Partial<TestDraft>) => setDraft((current) => ({ ...current, ...patch }));
  const audienceName = audiences.find((item) => item.id === draft.audience)?.name;
  const values = step > 1 && draft.keys.length === 1 ? draft.variants.map((variant, index) => {
    const key = draft.keys[0]!;
    return variant.texts[key] ?? (index === 0 ? valueText(variables.find((item) => item.key === key)?.default) : variant.name);
  }).join(' → ') : '';
  const summary = [
    draft.keys.join(', '), values || (step > 1 ? `${draft.variants.length} values` : ''),
    step > 2 ? whoWords(Number(draft.share), audienceName, draft.enrol) : '',
    step > 2 && draft.includeBuyers ? 'buyers included' : '',
  ].filter(Boolean).join(' · ');
  const go = (next: number) => {
    if (next > step) {
      const wrong = firstError(draft, variables);
      if (wrong >= 0 && wrong < next) { setError(stepError(draft, wrong, variables)); setStep(wrong); return; }
    }
    setError(''); setStep(next);
  };
  const save = async (queue = false) => {
    const wrong = firstError(draft, variables);
    if (wrong >= 0) { setStep(wrong); setError(stepError(draft, wrong, variables)); return; }
    setBusy(true); setError('');
    try {
      const body = testBody(draft, variables);
      const saved = await write<{ id: string }>(editing ? `${testsPath(game)}/${editing.id}` : testsPath(game), { method: editing ? 'PUT' : 'POST', body: JSON.stringify(body) });
      // The draft is saved either way: a refused queue must not leave the form to save it twice.
      if (queue) await add(saved.id).catch(toastError);
      else toast(editing ? 'Draft test saved.' : 'Draft test created.');
      onSaved(saved.id);
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };

  return (
    <section className="panel group-builder" aria-label="New test setup">
      <div className="group-steps" role="group" aria-label="Test setup steps">{STEPS.map((label, index) => <button type="button" key={label} aria-current={step === index ? 'step' : undefined} onClick={() => go(index)} disabled={busy}>{label}</button>)}</div>
      <p className="xp-choices" aria-live="polite">{summary || 'Choose a Config variable to begin.'}</p>
      <form className="panel-body group-step panel-form" noValidate onSubmit={(event) => { event.preventDefault(); if (step < STEPS.length - 1) go(step + 1); else void save(); }}>
        {step === 0 ? <VariablesStep draft={draft} variables={variables} update={update} /> : null}
        {step === 1 ? <ValuesStep draft={draft} variables={variables} update={update} /> : null}
        {step === 2 ? <AudienceStep game={game} draft={draft} audiences={audiences} update={update} /> : null}
        {step === 3 ? <GoalStep game={game} draft={draft} update={update} /> : null}
        {error ? <FormError error={error} /> : null}
        <div className="group-step-actions xp-step-actions">
          <div className="xp-inline"><Button type="button" disabled={busy} onClick={onCancel}>Cancel</Button>{step > 0 ? <Button type="button" disabled={busy} onClick={() => go(step - 1)}>Back</Button> : null}</div>
          {step < STEPS.length - 1 ? <Button type="submit" variant="primary">Next</Button> : <div className="xp-inline">
            {lead && !editing ? <Button type="button" disabled={busy} onClick={() => void save(true)}>Create and queue</Button> : null}
            <Button type="submit" variant="primary" loading={busy} loadingLabel="Saving…">{editing ? 'Save draft' : 'Create draft'}</Button>
          </div>}
        </div>
      </form>
    </section>
  );
}

type StepProps = { draft: TestDraft; update: (patch: Partial<TestDraft>) => void };

function VariablesStep({ draft, variables, update }: StepProps & { variables: Variable[] }): ReactElement {
  return (
    <>
      <Section title="Name" need="required">
        <input id="test-name" aria-label="Name" maxLength={120} placeholder="Longer wait between ads" value={draft.name} onChange={(event) => update({ name: event.target.value })} />
      </Section>
      <Section title="Variables to change" need="required">
        {variables.length ? <ListPicker label="Variables" add="Choose variables" searchLabel="Search variables" value={draft.keys} options={variables.map((item) => ({ value: item.key, label: item.key, hint: `now ${valueText(item.default)}` }))} onChange={(keys) => update({ keys })} />
          : <p className="help">Add variables on Config first.</p>}
      </Section>
      <Section title="Idea" need="required">
        <textarea id="test-idea" aria-label="Idea" maxLength={2000} placeholder="What should change, why you expect it to help, and the numbers behind it" value={draft.hypothesis} onChange={(event) => update({ hypothesis: event.target.value })} />
      </Section>
    </>
  );
}

function ValuesStep({ draft, variables, update }: StepProps & { variables: Variable[] }): ReactElement {
  const chosen = variables.filter((item) => draft.keys.includes(item.key));
  const setText = (index: number, key: string, text: string) => update({ variants: draft.variants.map((variant, position) => position === index ? { ...variant, texts: { ...variant.texts, [key]: text } } : variant) });
  return (
    <>
      <div className="xp-variants">
        {draft.variants.map((variant, index) => (
          <fieldset key={variant.id} className="xp-fieldset xp-variant"><legend>{index === 0 ? variant.name : index === 1 ? 'New values' : `Option ${variant.id}`}</legend>
            {index === 0 ? <>
              {chosen.map((item) => <p key={item.key} className="xp-current"><code>{item.key}</code> {item.key in variant.texts ? variant.texts[item.key] : valueText(item.default)}</p>)}
            </> : <>
              <Field label="Name" htmlFor={`variant-${variant.id}`}><input id={`variant-${variant.id}`} maxLength={80} value={variant.name} onChange={(event) => update({ variants: draft.variants.map((item, position) => (position === index ? { ...item, name: event.target.value } : item)) })} /></Field>
              {chosen.map((item) => <Field key={item.key} label={item.key} htmlFor={`variant-${variant.id}-${item.key}`}><ValueInput id={`variant-${variant.id}-${item.key}`} label={item.key} type={item.type} allowed={item.allowed} value={variant.texts[item.key] ?? ''} onChange={(text) => setText(index, item.key, text)} /></Field>)}
              {index > 1 ? <Button size="sm" variant="ghost" onClick={() => update({ variants: draft.variants.filter((_, position) => position !== index) })}>Remove variant</Button> : null}
            </>}
          </fieldset>
        ))}
      </div>
      {draft.variants.length < 5 ? <div><Button size="sm" icon="plus" onClick={() => update(addVariant(draft))}>Add variant</Button></div> : null}
    </>
  );
}

const ENROL = [{ value: 'new', label: 'New players' }, { value: 'all', label: 'All players' }] as const;

function AudienceStep({ game, draft, audiences, update }: StepProps & { game: Game; audiences: Audience[] }): ReactElement {
  const active = (useRead<ExperimentList>(testsPath(game)).data?.experiments ?? []).filter((test) => test.status === 'running' || test.status === 'paused');
  const used = active.reduce((sum, test) => sum + test.share_percent, 0);
  const audience = audiences.find((item) => item.id === draft.audience);
  const keptOut = useConfig(game).data?.settings.protect_payers ?? false;
  const before = useRef<Partial<TestDraft>>({ enrol: 'new' });
  const choose = (id: string) => {
    // Buyers are known only after they buy, so a test of them takes everyone, not new players.
    // Choosing another audience again brings back what was chosen before.
    const was = onlyBuyers(audience);
    const buyers = onlyBuyers(audiences.find((item) => item.id === id));
    if (buyers && !was) before.current = { enrol: draft.enrol, includeBuyers: draft.includeBuyers };
    update({ audience: id, ...(buyers ? { enrol: 'all' as const, includeBuyers: false } : was ? before.current : {}) });
  };
  return (
    <>
      <Section title="Who is in it" need="required">
      <div className="group-fields">
        <Field label="Audience"><Pick label="Audience" field="audience" value={draft.audience} searchLabel="Search audiences" options={[{ value: '', label: 'Everyone' }, ...audiences.filter((item) => !item.protected).map((item) => ({ value: item.id, label: item.name }))]} onChange={choose} /></Field>
        <Field label="Share of them in the test (%)" htmlFor="test-share"><input id="test-share" type="number" min={1} max={100} value={draft.share} onChange={(event) => update({ share: event.target.value })} /></Field>
      </div>
      {used + Number(draft.share) > 100 ? <p className="help">{active.length === 1 ? active[0]!.name : `${active.length} tests`} already {active.length === 1 ? 'has' : 'have'} {number(used)}% of players. Starting offers a split or the queue.</p> : null}
      {onlyBuyers(audience) ? null : <div className="field"><label>Who enters</label><Chips single label="Who enters" options={ENROL} selected={[draft.enrol]} onChange={([enrol]) => { if (enrol) update({ enrol }); }} /></div>}
      {keptOut && audience?.rules.payer == null ? <div className="switch-row"><span>Include players who buy</span><Switch label="Include players who buy" on={draft.includeBuyers} onChange={(includeBuyers) => update({ includeBuyers })} /></div> : null}
      </Section>
      <Section title="Split between variants (%)" need="optional">
        <div className="group-fields">
          {draft.variants.map((variant, index) => (
            <Field key={variant.id} label={variant.name} htmlFor={`split-${variant.id}`}>
              <input id={`split-${variant.id}`} type="number" min={1} max={100} placeholder="equal" value={variant.split ?? ''}
                onChange={(event) => update({ variants: draft.variants.map((item, position) => (position === index ? { ...item, split: event.target.value } : item)) })} />
            </Field>
          ))}
        </div>
      </Section>
      <Section title="More choices" need="optional" fold>
        <div className="group-fields">
          <Field label="Kind"><Pick<TestDraft['kind']> plain label="Kind" field="kind" value={draft.kind} options={[{ value: 'ab', label: 'A/B: fixed split' }, { value: 'bandit', label: 'Self-adjusting: more players to the better variant' }]} onChange={(kind) => update({ kind })} /></Field>
        </div>
        <div className="switch-row"><span>Take players out when they become protected</span><Switch label="Take players out when they become protected" on={draft.removeProtected} onChange={(removeProtected) => update({ removeProtected })} /></div>
      </Section>
    </>
  );
}

function GoalStep({ game, draft, update }: StepProps & { game: Game }): ReactElement {
  const options = (names: MetricName[]) => names.map((name) => ({ value: name, label: metricLabel(name) }));
  const setGuard = (index: number, patch: Partial<TestDraft['guards'][number]>) => update({ guards: draft.guards.map((guard, position) => (position === index ? { ...guard, ...patch } : guard)) });
  const unused = METRIC_NAMES.find((name) => name !== draft.goal && !draft.guards.some((guard) => guard.metric === name));
  return (
    <>
      <Section title="Goal" need="required">
        <Pick<MetricName> label="Goal" field="goal" value={draft.goal} searchLabel="Search measures" groupBy={metricGroup} options={options(GOAL_METRICS)} onChange={(goal) => update({ goal })} />
      </Section>
      <Section title="Duration and safety checks" need="optional" fold summary={`${draft.minDays} to ${draft.maxDays} days`}>
      <div className="group-fields">
        <Field label="Shortest (days)" htmlFor="test-min"><input id="test-min" type="number" min={1} max={90} value={draft.minDays} onChange={(event) => update({ minDays: event.target.value })} /></Field>
        <Field label="Longest (days)" htmlFor="test-max"><input id="test-max" type="number" min={1} max={180} value={draft.maxDays} onChange={(event) => update({ maxDays: event.target.value })} /></Field>
      </div>
      <fieldset className="xp-fieldset"><legend title="The system stops a variant that is clearly worse than the current values on one of these.">Safety checks</legend>
        {draft.guards.map((guard, index) => (
          <div className="xp-guard" key={index}>
            <Pick<MetricName> label={`Safety check ${index + 1}`} field="guard" value={guard.metric} searchLabel="Search measures" groupBy={metricGroup} options={options(METRIC_NAMES)} onChange={(metric) => setGuard(index, { metric })} />
            <label className="xp-inline-field" title="Stop the variant when it falls this far below the current values"><input aria-label={`Safety check ${index + 1}, stop at a drop of (%)`} type="number" min={1} max={100} value={guard.drop} onChange={(event) => setGuard(index, { drop: event.target.value })} /><span>% drop stops it</span></label>
            <button type="button" className="icon-button" aria-label={`Remove safety check ${index + 1}`} onClick={() => update({ guards: draft.guards.filter((_, position) => position !== index) })}>×</button>
          </div>
        ))}
        {unused && draft.guards.length < 6 ? <div><Button size="sm" icon="plus" onClick={() => update({ guards: [...draft.guards, { metric: unused, drop: '10' }] })}>Add safety check</Button></div> : null}
      </fieldset>
        <div className="switch-row"><span>Start from what similar games’ tests found</span><Switch label="Start from what similar games’ tests found" on={draft.useLearnings} onChange={(useLearnings) => update({ useLearnings })} /></div>
      </Section>
      <Section title="Estimate time and players" need="optional" fold>
        <PlanStep game={game} draft={draft} update={update} />
      </Section>
    </>
  );
}

function PlanStep({ game, draft, update }: StepProps & { game: Game }): ReactElement {
  const change = Number(draft.change);
  const body = useDebounced({ goal: draft.goal, change_percent: change > 0 ? change : 10, audience_id: draft.audience || null, share_percent: Number(draft.share) || 100, variants: draft.variants.length, enrol: draft.enrol, include_buyers: draft.includeBuyers, max_days: Math.min(180, Math.max(1, Math.round(Number(draft.maxDays)) || 42)) });
  const plan = useRead<Plan>(`${testsPath(game)}/plan`, { body });
  return (
    <>
      <Field label={`Change to detect in ${metricLabel(draft.goal)} (%)`} htmlFor="plan-change"><input id="plan-change" type="number" min={1} max={500} value={draft.change} onChange={(event) => update({ change: event.target.value })} /></Field>
      {plan.data ? (plan.data.available ? <>
        <p className="answer-line">{plan.data.summary}</p>
        {plan.data.length_needed != null && plan.data.length_needed > Number(draft.maxDays) ? <p className="xp-warning" role="alert"><Tag kind="warn">Too long</Tag> That is more than the longest length of {draft.maxDays} days, so the test would end undecided. Look for a bigger change, a bigger share or a longer length.</p> : null}
        <Facts rows={[
          ['New players a day', plan.data.new_players_per_day.toLocaleString(undefined, { maximumFractionDigits: 1 })],
          ['Played this week', number(plan.data.active_players_7d)],
        ]} />
      </> : <p className="answer-line">{plan.data.reason}</p>)
        : plan.isError ? <LoadError error={plan.error} onRetry={() => void plan.refetch()} /> : <Spinner label="Working out the plan…" />}
    </>
  );
}
