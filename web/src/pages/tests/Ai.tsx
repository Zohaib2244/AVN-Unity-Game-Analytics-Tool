// The AI planner's tabs on Tests: the inbox of proposals a lead approves or rejects, goals with where the
// game is now, learnings with the what-if estimate (always with its Explain), and the setup: the game's
// profile, the AI setting (admin) and the planner's runs.
import type { UseQueryResult } from '@tanstack/react-query';
import { useState, type ReactElement } from 'react';
import { createPortal } from 'react-dom';
import { Link } from '@tanstack/react-router';
import { Button, Segmented, Tag } from '@avn/ui';
import { errorMessage, useRead, write } from '@/api';
import { number, whenText } from '@/lib/format';
import { gamePath, gameURL } from '@/lib/games';
import { storeSet } from '@/lib/store';
import type { Game } from '@/lib/types';
import { ConfirmDialog, Empty, Skeleton, useNotify } from '@/components/feedback';
import { CountryPicker } from '@/components/CountryPicker';
import { Drawer } from '@/components/Drawer';
import { Field, FormError } from '@/components/forms';
import { Chips, Section } from '@/components/panels';
import { Switch } from '../experimental/parts';
import { Pick } from '@/components/Pick';
import { GOAL_METRICS, METRICS, METRIC_NAMES, effectsText, figureText, formatMetric, metricGroup, metricLabel, relativeText, serverMessage, valueText } from '../experiments/model';
import { Facts, LEAD_ONLY, Region, configPath, useConfig, useRoles } from '../experiments/parts';
import type { AiMode, Audience, ConfigOverview, Estimate, Experiment, GameProfile, Goal, Inbox, Learning, MetricName, PlannerRuns, ProfileRead, Proposal } from '../experiments/types';

const KIND_WORDS: Record<string, string> = { experiment: 'Start a test', decision: 'Decide a test', config: 'Change a value', profile: 'Game profile', variable: 'New variable', audience: 'Audience' };

/** What approving a proposal would do, in words. */
function proposalWhat(proposal: Proposal, tests: Experiment[], audiences: Audience[]): string {
  const payload = proposal.payload;
  const test = tests.find((item) => item.id === payload.experiment_id);
  const audience = audiences.find((item) => item.id === payload.audience_id)?.name;
  if (proposal.kind === 'experiment') return `Starts “${test?.name ?? payload.experiment_id}”, or queues it while others run.`;
  if (proposal.kind === 'decision') return `Ships ${test?.variants.find((variant) => variant.id === payload.variant)?.name ?? payload.variant} of “${test?.name ?? payload.experiment_id}”${audience ? ` to ${audience}` : ''}.`;
  if (proposal.kind === 'config') return `Sets ${String(payload.key)} to ${valueText(payload.value)}${audience ? ` for ${audience}` : ' for everyone'} and publishes.`;
  if (proposal.kind === 'profile') return 'Replaces the game profile.';
  return '';
}

const evidenceText = (item: unknown): string => (typeof item === 'string' ? item : item && typeof item === 'object' && 'summary' in item ? String((item as { summary: unknown }).summary) : JSON.stringify(item));

/* ─── Inbox ─── */
export function InboxView({ game, inbox, tests, audiences }: { game: Game; inbox: Inbox; tests: Experiment[]; audiences: Audience[] }): ReactElement {
  const { lead } = useRoles();
  const { toast } = useNotify();
  const [shown, setShown] = useState<'waiting' | 'all'>('waiting');
  const all = useRead<Inbox>(shown === 'all' ? `${gameURL(game)}/experiment-inbox?all=true` : null);
  const [rejecting, setRejecting] = useState<Proposal | null>(null);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState('');
  const proposals = shown === 'all' ? all.data?.proposals ?? [] : inbox.proposals;
  const requests = inbox.variable_requests.length;
  const decide = async (proposal: Proposal, approve: boolean, reason = '') => {
    const decided = await write<Proposal>(`${gameURL(game)}/experiment-inbox/${proposal.id}/decision`, { method: 'POST', body: JSON.stringify({ approve, note: reason }) });
    toast(approve ? decided?.result?.queued ? 'Approved. The test joined the queue.' : `Approved: ${proposal.title}` : 'Rejected. The reason is kept as a learning.');
  };
  const approve = async (proposal: Proposal) => {
    setBusy(proposal.id);
    try { await decide(proposal, true); } catch (error) { toast(serverMessage(errorMessage(error)), null, 'error'); } finally { setBusy(''); }
  };
  return (
    <section className="panel">
      <div className="panel-header"><h2>Proposals</h2><Segmented<'waiting' | 'all'> label="Show" value={shown} onChange={setShown} options={[{ value: 'waiting', label: 'Waiting' }, { value: 'all', label: 'All' }]} /></div>
      {requests ? <p className="xp-note"><Link to={gamePath(game, 'config')} onClick={() => storeSet(`avn-config-tab-${game.id}`, 'requests')}>{number(requests)} variable request{requests === 1 ? '' : 's'}</Link> also wait{requests === 1 ? 's' : ''} on Config.</p> : null}
      {proposals.length ? <ul className="xp-cards">{proposals.map((proposal) => (
        <li key={proposal.id} className="xp-card">
          <div className="xp-card-head"><b>{proposal.title}</b><Tag kind="plain">{KIND_WORDS[proposal.kind] ?? proposal.kind}</Tag>{proposal.via === 'ai' ? <Tag kind="accent">AI</Tag> : null}{proposal.status !== 'pending' ? <Tag kind={proposal.status === 'approved' ? 'ok' : proposal.status === 'failed' ? 'bad' : 'plain'}>{proposal.status}</Tag> : null}<span className="muted small">{whenText(proposal.created_at)}</span></div>
          <p className="small"><b>If approved:</b> {proposalWhat(proposal, tests, audiences)}</p>
          {proposal.reasoning ? <p className="small xp-reasoning">{proposal.reasoning}</p> : null}
          {proposal.evidence.length ? <details className="xp-evidence"><summary>Evidence ({proposal.evidence.length})</summary><ul>{proposal.evidence.map((item, index) => <li key={index}>{evidenceText(item)}</li>)}</ul></details> : null}
          {proposal.note ? <p className="small muted">{proposal.decided_by}: {proposal.note}</p> : null}
          {proposal.status === 'pending' ? (lead
            ? <div className="xp-card-actions"><Button onClick={() => setRejecting(proposal)}>Reject</Button><Button loading={busy === proposal.id} loadingLabel="Approving…" onClick={() => void approve(proposal)}>Approve</Button></div>
            : <p className="muted small">{LEAD_ONLY.replace('does this', 'approves proposals')}</p>) : null}
        </li>
      ))}</ul> : <div className="panel-body"><p className="help">{shown === 'all' && all.isFetching ? 'Loading…' : 'Nothing waiting.'}</p></div>}
      <ConfirmDialog open={!!rejecting} onClose={() => { setRejecting(null); setNote(''); }} title={`Reject “${rejecting?.title ?? ''}”?`} label="Reject"
        message={<><label htmlFor="reject-note">Why (kept so it isn’t proposed again)</label><input id="reject-note" className="xp-wide" maxLength={2000} value={note} onChange={(event) => setNote(event.target.value)} /></>}
        onConfirm={async () => { await decide(rejecting!, false, note); setNote(''); }} />
    </section>
  );
}

/* ─── Goals ─── */
const isRate = (metric: MetricName): boolean => METRICS[metric].kind === 'rate';

export function GoalsView({ game, audiences, slot }: { game: Game; audiences: Audience[]; slot: HTMLElement | null }): ReactElement {
  const { lead } = useRoles();
  const path = `${gameURL(game)}/experiment-goals?progress=true`;
  const query = useRead<Goal[]>(path);
  const [editing, setEditing] = useState<Goal | null | undefined>(undefined);
  const names = Object.fromEntries(audiences.map((item) => [item.id, item.name]));
  return (
    <>
      <Region query={query} path={path} skeleton={<Skeleton rows={3} columns={5} />} note={false}>{(goals) => goals.length ? (
        <section className="panel">
          {lead ? (slot ? createPortal(<Button variant="primary" icon="plus" onClick={() => setEditing(null)}>Add goal</Button>, slot) : null) : <p className="xp-note">{LEAD_ONLY.replace('does this', 'sets goals')}</p>}
          <div className="table-wrap"><table className="xp-table xp-stack">
            <thead><tr><th>Goal</th><th>Measure</th><th className="num" title="From players who started 1 to 45 days ago">Now</th><th className="num">Target</th><th>Reached</th><th>By</th></tr></thead>
            <tbody>{goals.map((goal) => (
              <tr key={goal.id} className={goal.active ? undefined : 'muted'}>
                <td>{lead ? <button type="button" className="link-button xp-name" onClick={() => setEditing(goal)}>{goal.name}</button> : goal.name}{goal.active ? null : <> <Tag kind="plain">Paused</Tag></>}</td>
                <td data-label="Measure">{metricLabel(goal.metric)}{goal.audience_id ? `, ${names[goal.audience_id] ?? 'removed audience'}` : ''}</td>
                <td className="num" data-label="Now">{figureText(goal.metric, goal.current)}</td>
                <td className="num" data-label="Target">{figureText(goal.metric, goal.target)}</td>
                <td data-label="Reached">{goal.reached == null ? '—' : goal.reached ? 'Yes' : 'Not yet'}</td>
                <td data-label="By">{goal.deadline ? whenText(goal.deadline) : '—'}</td>
              </tr>
            ))}</tbody>
          </table></div>
        </section>
      ) : <Empty title="No goals yet" action={lead ? <Button variant="primary" icon="plus" onClick={() => setEditing(null)}>Add goal</Button> : undefined}>{lead ? 'The planner works toward the target you set.' : 'A team lead sets the target the planner works toward.'}</Empty>}</Region>
      <GoalDialog game={game} goal={editing} audiences={audiences} onClose={() => setEditing(undefined)} />
    </>
  );
}

function GoalDialog({ game, goal, audiences, onClose }: { game: Game; goal: Goal | null | undefined; audiences: Audience[]; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const open = goal !== undefined;
  const [name, setName] = useState('');
  const [metric, setMetric] = useState<MetricName>('retention_d1');
  const [target, setTarget] = useState('');
  const [audience, setAudience] = useState('');
  const [deadline, setDeadline] = useState('');
  const [notes, setNotes] = useState('');
  const [active, setActive] = useState(true);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [seen, setSeen] = useState<Goal | null | undefined>(undefined);
  if (goal !== seen) {
    setSeen(goal);
    setName(goal?.name ?? ''); setMetric(goal?.metric ?? 'retention_d1'); setAudience(goal?.audience_id ?? ''); setDeadline(goal?.deadline ?? ''); setNotes(goal?.notes ?? ''); setActive(goal?.active ?? true); setError('');
    setTarget(goal ? String(isRate(goal.metric) ? Math.round(goal.target * 1000) / 10 : goal.target) : '');
  }
  const unit = isRate(metric) ? '%' : METRICS[metric].kind === 'money' ? 'USD' : '';
  const save = async () => {
    const value = Number(target);
    if (!name.trim()) { setError('Name the goal.'); return; }
    if (target.trim() === '' || !Number.isFinite(value)) { setError('Give a target number.'); return; }
    setBusy(true); setError('');
    try {
      await write(goal ? `${gameURL(game)}/experiment-goals/${goal.id}` : `${gameURL(game)}/experiment-goals`, { method: goal ? 'PUT' : 'POST', body: JSON.stringify({ name: name.trim(), metric, target: isRate(metric) ? value / 100 : value, audience_id: audience || null, deadline: deadline || null, notes, active }) });
      toast('Goal saved.'); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <>
      <Drawer open={open} onClose={() => { if (!busy) onClose(); }} title={goal ? 'Edit goal' : 'Add goal'}
        footer={<div className="xp-drawer-foot">
          {error ? <FormError error={error} /> : null}
          <div className="xp-drawer-actions">{goal ? <Button variant="danger-o" onClick={() => setDeleting(true)}>Delete</Button> : <span />}<Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Save goal</Button></div>
        </div>}>
        <form className="panel-form" onSubmit={(event) => event.preventDefault()}>
          <Section title="The goal" need="required">
            <Field label="Name" htmlFor="goal-name"><input id="goal-name" maxLength={120} value={name} onChange={(event) => setName(event.target.value)} /></Field>
            <div className="xp-pair">
              <Field label="Measure"><Pick<MetricName> label="Measure" field="metric" value={metric} searchLabel="Search measures" groupBy={metricGroup} options={GOAL_METRICS.map((item) => ({ value: item, label: metricLabel(item) }))} onChange={setMetric} /></Field>
              <Field label={`Target${unit ? ` (${unit})` : ''}`} htmlFor="goal-target"><input id="goal-target" inputMode="decimal" value={target} onChange={(event) => setTarget(event.target.value)} /></Field>
            </div>
          </Section>
          <Section title="Who and by when" need="optional">
            <div className="xp-pair">
              <Field label="For"><Pick label="For" field="audience" value={audience} searchLabel="Search audiences" options={[{ value: '', label: 'Every player' }, ...audiences.map((item) => ({ value: item.id, label: item.name }))]} onChange={setAudience} /></Field>
              <Field label="By" htmlFor="goal-deadline"><input id="goal-deadline" type="date" value={deadline} onChange={(event) => setDeadline(event.target.value)} /></Field>
            </div>
          </Section>
          <Section title="Notes" need="optional">
            <textarea id="goal-notes" aria-label="Notes" maxLength={2000} value={notes} onChange={(event) => setNotes(event.target.value)} />
          </Section>
          <div className="switch-row"><span>The planner works toward it</span><Switch label="The planner works toward it" on={active} onChange={setActive} /></div>
        </form>
      </Drawer>
      <ConfirmDialog open={deleting} onClose={() => setDeleting(false)} title={`Delete the goal ${goal?.name ?? ''}?`} label="Delete goal" danger message="The planner stops working toward it."
        onConfirm={async () => { await write(`${gameURL(game)}/experiment-goals/${goal!.id}`, { method: 'DELETE' }); toast('Goal deleted.'); onClose(); }} />
    </>
  );
}

/* ─── Learnings and the what-if estimate ─── */
const EVIDENCE = [{ value: 'weak', label: 'Weak' }, { value: 'medium', label: 'Medium' }, { value: 'strong', label: 'Strong' }];
const SIMILAR = [{ value: '1', label: 'This game' }, { value: '0.3', label: 'Similar games' }, { value: '0', label: 'All games' }];
const STATUS_LABELS: Record<Learning['status'], string> = { shipped: 'Shipped', rolled_back: 'Rolled back', inconclusive: 'Inconclusive', rejected: 'Rejected idea', observation: 'Observation' };

export function LearningsView({ game, config, audiences }: { game: Game; config: ConfigOverview | undefined; audiences: Audience[] }): ReactElement {
  const { lead } = useRoles();
  const { toast } = useNotify();
  const [search, setSearch] = useState('');
  const [similar, setSimilar] = useState('0.3');
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState<Learning | null>(null);
  const params = new URLSearchParams({ min_similarity: similar, ...(search.trim() ? { search: search.trim() } : {}) });
  const path = `${gameURL(game)}/learnings?${params}`;
  const query = useRead<Learning[]>(path);
  return (
    <>
      <section className="panel">
        <div className="panel-header xp-toolbar">
          <input className="xp-search" type="search" aria-label="Search learnings" placeholder="Search" value={search} onChange={(event) => setSearch(event.target.value)} />
          <Segmented label="From" value={similar} onChange={setSimilar} options={SIMILAR} />
          <Button icon="plus" onClick={() => setAdding(true)}>Add learning</Button>
        </div>
        <Region query={query} path={path} skeleton={<Skeleton rows={4} columns={5} />} note={false}>{(rows) => rows.length ? (
          <div className="table-wrap"><table className="xp-table xp-stack">
            <thead><tr><th>Learning</th><th>Variable</th><th>Effect</th><th title="What happened, and how strong the evidence is">Outcome</th><th className="num" title="How far a result from another game applies here (1 = this game)">Match</th>{lead ? <th><span className="sr-only">Remove</span></th> : null}</tr></thead>
            <tbody>{rows.map((row) => (
              <tr key={row.id}>
                <td className="xp-detail" title={[row.summary, row.change, row.audience, row.notes].filter(Boolean).join('\n')}>{row.summary}{row.via === 'ai' ? <> <Tag kind="accent">AI</Tag></> : null}</td>
                <td data-label="Variable">{row.variable ? <code>{row.variable}</code> : '—'}</td>
                <td className="xp-detail" data-label="Effect" title={effectsText(row.effects)}>{effectsText(row.effects)}</td>
                <td data-label="Outcome" title={row.players ? `${number(row.players)} players` : undefined}>{STATUS_LABELS[row.status]}, {row.evidence}</td>
                <td className="num" data-label="Match">{row.game_id === game.id ? 'This game' : row.similarity.toFixed(1)}</td>
                {lead ? <td className="xp-row-action">{row.game_id === game.id ? <button type="button" className="icon-button" aria-label={`Remove ${row.summary}`} onClick={() => setRemoving(row)}>×</button> : null}</td> : null}
              </tr>
            ))}</tbody>
          </table></div>
        ) : <div className="panel-body"><p className="help">{search ? 'No learnings match.' : 'No learnings yet. Decided tests and rejected ideas add them.'}</p></div>}</Region>
      </section>
      <EstimatePanel game={game} config={config} audiences={audiences} />
      <LearningDialog game={game} open={adding} variables={config?.variables.map((item) => item.key) ?? []} onClose={() => setAdding(false)} />
      <ConfirmDialog open={!!removing} onClose={() => setRemoving(null)} title="Remove this learning?" label="Remove" danger message={removing?.summary ?? ''}
        onConfirm={async () => { await write(`${gameURL(game)}/learnings/${removing!.id}`, { method: 'DELETE' }); toast('Learning removed.'); }} />
    </>
  );
}

function LearningDialog({ game, open, variables, onClose }: { game: Game; open: boolean; variables: string[]; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [form, setForm] = useState({ summary: '', variable: '', change: '', audience: '', metric: '' as MetricName | '', effect: '', evidence: 'weak', status: 'observation', notes: '' });
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const set = (patch: Partial<typeof form>) => setForm((current) => ({ ...current, ...patch }));
  const save = async () => {
    if (!form.summary.trim()) { setError('Say what was learned in one line.'); return; }
    const effect = Number(form.effect);
    if (form.metric && (form.effect.trim() === '' || !Number.isFinite(effect))) { setError('Give the effect as a percentage, e.g. 11 or -2.'); return; }
    setBusy(true); setError('');
    try {
      await write(`${gameURL(game)}/learnings`, { method: 'POST', body: JSON.stringify({ summary: form.summary.trim(), variable: form.variable || null, change: form.change, audience: form.audience, effects: form.metric ? { [form.metric]: effect / 100 } : {}, evidence: form.evidence, status: form.status, notes: form.notes }) });
      toast('Learning added.'); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <Drawer open={open} onClose={() => { if (!busy) onClose(); }} title="Add learning"
      footer={<div className="xp-drawer-foot">
        {error ? <FormError error={error} /> : null}
        <div className="xp-drawer-actions"><Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Add learning</Button></div>
      </div>}>
      <form className="panel-form" onSubmit={(event) => event.preventDefault()}>
        <Section title="What was learned" need="required">
          <input id="learn-summary" aria-label="What was learned" maxLength={300} placeholder="Longer ad breaks kept more players" value={form.summary} onChange={(event) => set({ summary: event.target.value })} />
        </Section>
        <Section title="What changed" need="optional" fold summary={[form.variable, form.change, form.audience].filter(Boolean).join(', ')}>
          <div className="xp-pair">
            <Field label="Variable"><Pick label="Variable" field="variable" value={form.variable} searchLabel="Search variables" options={[{ value: '', label: 'None' }, ...variables.map((key) => ({ value: key, label: key }))]} onChange={(variable) => set({ variable })} /></Field>
            <Field label="Change" htmlFor="learn-change"><input id="learn-change" maxLength={200} placeholder="90 → 60 s" value={form.change} onChange={(event) => set({ change: event.target.value })} /></Field>
          </div>
          <Field label="Who it was for" htmlFor="learn-audience"><input id="learn-audience" maxLength={200} value={form.audience} onChange={(event) => set({ audience: event.target.value })} /></Field>
        </Section>
        <Section title="Measured effect" need="optional" fold summary={form.metric ? `${metricLabel(form.metric)} ${form.effect}%` : ''}>
          <div className="xp-pair">
            <Field label="Measure"><Pick label="Measure" field="metric" value={form.metric} searchLabel="Search measures" groupBy={metricGroup} options={[{ value: '', label: 'None' }, ...METRIC_NAMES.map((item) => ({ value: item, label: metricLabel(item) }))]} onChange={(metric) => set({ metric: metric as MetricName | '' })} /></Field>
            <Field label="Effect (%)" htmlFor="learn-effect"><input id="learn-effect" inputMode="decimal" disabled={!form.metric} value={form.effect} onChange={(event) => set({ effect: event.target.value })} /></Field>
          </div>
        </Section>
        <Section title="How sure" need="optional">
          <Field label="Evidence"><Chips single label="Evidence" options={EVIDENCE} selected={[form.evidence]} onChange={([evidence]) => { if (evidence) set({ evidence }); }} /></Field>
          <Field label="Outcome"><Chips single label="Outcome" options={Object.entries(STATUS_LABELS).map(([value, label]) => ({ value, label }))} selected={[form.status]} onChange={([status]) => { if (status) set({ status }); }} /></Field>
        </Section>
        <Section title="Notes" need="optional">
          <textarea id="learn-notes" aria-label="Notes" maxLength={2000} value={form.notes} onChange={(event) => set({ notes: event.target.value })} />
        </Section>
      </form>
    </Drawer>
  );
}

function EstimatePanel({ game, config, audiences }: { game: Game; config: ConfigOverview | undefined; audiences: Audience[] }): ReactElement {
  const variables = config?.variables ?? [];
  const [variable, setVariable] = useState('');
  const [metric, setMetric] = useState<MetricName>('retention_d1');
  const [change, setChange] = useState('');
  const [audience, setAudience] = useState('');
  const [asked, setAsked] = useState<Record<string, unknown> | null>(null);
  const estimate = useRead<Estimate>(asked ? `${gameURL(game)}/learnings/estimate` : null, { body: asked ?? undefined });
  const chosen = variable || variables[0]?.key || '';
  return (
    <section className="panel">
      <div className="panel-header"><h2 title="An estimate from earlier results on this game and similar ones. It is never a result: only a test settles it.">What if</h2></div>
      <form className="panel-body xp-estimate-form" onSubmit={(event) => { event.preventDefault(); if (chosen) setAsked({ variable: chosen, metric, change, audience_id: audience || null }); }}>
        <Field label="Change"><Pick label="Variable" field="variable" value={chosen} searchLabel="Search variables" disabled={!variables.length} options={variables.length ? variables.map((item) => ({ value: item.key, label: item.key })) : [{ value: '', label: config ? 'No variables yet' : 'Variables unavailable' }]} onChange={setVariable} /></Field>
        <Field label="How" htmlFor="what-if-change"><input id="what-if-change" maxLength={200} placeholder="90 → 60" value={change} onChange={(event) => setChange(event.target.value)} /></Field>
        <Field label="Measure"><Pick<MetricName> label="Measure" field="metric" value={metric} searchLabel="Search measures" groupBy={metricGroup} options={METRIC_NAMES.map((item) => ({ value: item, label: metricLabel(item) }))} onChange={setMetric} /></Field>
        <Field label="For"><Pick label="For" field="audience" value={audience} searchLabel="Search audiences" options={[{ value: '', label: 'Every player' }, ...audiences.map((item) => ({ value: item.id, label: item.name }))]} onChange={setAudience} /></Field>
        <div className="xp-estimate-go"><Button type="submit" variant="primary" disabled={!chosen} loading={estimate.isFetching} loadingLabel="Estimating…">Estimate</Button></div>
      </form>
      {estimate.data ? <EstimateResult estimate={estimate.data} /> : estimate.isError ? <p className="panel-body error" role="alert">{errorMessage(estimate.error)}</p> : null}
    </section>
  );
}

function EstimateResult({ estimate }: { estimate: Estimate }): ReactElement {
  if (!estimate.available) return (
    <div className="panel-body xp-estimate">
      <p className="answer-line"><Tag kind="plain">No estimate</Tag> {estimate.reason}</p>
      {estimate.cheapest_test ? <p className="small"><b>A test would settle it:</b> {estimate.cheapest_test}</p> : null}
    </div>
  );
  const after = estimate.baseline != null ? ` From ${formatMetric(estimate.metric, estimate.baseline)} now to about ${formatMetric(estimate.metric, estimate.baseline * (1 + estimate.low))} to ${formatMetric(estimate.metric, estimate.baseline * (1 + estimate.high))}.` : '';
  return (
    <div className="panel-body xp-estimate">
      <p className="answer-line"><Tag kind="warn">{estimate.label}</Tag> {metricLabel(estimate.metric)} likely {relativeText(estimate.low)} to {relativeText(estimate.high)} ({estimate.confidence} confidence).{after}</p>
      <h3 className="xp-subhead">Explain</h3>
      {estimate.explain.evidence.length ? <div className="table-wrap"><table className="xp-table xp-stack">
        <thead><tr><th>Earlier result</th><th>Change</th><th className="num">Effect</th><th>Evidence</th><th className="num" title="How far that game’s result applies here">Match</th><th className="num" title="Match × evidence strength">Weight</th></tr></thead>
        <tbody>{estimate.explain.evidence.map((row) => <tr key={row.learning_id}><td className="xp-detail" title={row.summary}>{row.summary}</td><td data-label="Change">{row.change || '—'}</td><td className="num" data-label="Effect">{relativeText(row.effect)}</td><td data-label="Evidence">{row.evidence}</td><td className="num" data-label="Match">{row.similarity.toFixed(1)}</td><td className="num" data-label="Weight">{row.weight.toFixed(2)}</td></tr>)}</tbody>
      </table></div> : null}
      <Facts rows={[
        ['Arithmetic', estimate.explain.arithmetic],
        ['Assumes', <ul className="xp-list">{estimate.explain.assumptions.map((item) => <li key={item}>{item}</li>)}</ul>],
        ['Wrong if', estimate.explain.would_prove_it_wrong],
        ['Cheapest test', estimate.explain.cheapest_test ?? '—'],
      ]} />
    </div>
  );
}

/* ─── Setup: profile, AI setting, planner runs ─── */
const DEVICES: Record<string, string> = { low: 'Mostly low-end', mid: 'Mostly mid-range', high: 'Mostly high-end', mixed: 'Mixed' };
const MONETISATION: Record<string, string> = { '': '—', ads: 'Ads', purchases: 'Purchases', both: 'Ads and purchases' };
const MODES: Array<{ value: AiMode; label: string }> = [{ value: 'off', label: 'Off' }, { value: 'advise', label: 'Advise' }, { value: 'propose', label: 'Propose' }];
const MODE_WORDS: Record<AiMode, string> = { off: 'The AI has no access to config, audiences or tests.', advise: 'NutBot answers and drafts when asked; it never wakes up by itself.', propose: 'The planner also wakes up on its own and fills the inbox. A lead approves everything.' };

export function SetupView({ game }: { game: Game }): ReactElement {
  const { lead } = useRoles();
  const config = useConfig(game);
  const profilePath = `${gameURL(game)}/game-profile`;
  const runsPath = `${gameURL(game)}/planner-runs`;
  const profile = useRead<ProfileRead>(profilePath); // the panels below read the same keys: one request each
  const runs = useRead<PlannerRuns>(runsPath);
  const planner = useAskPlanner(runsPath);
  const [editing, setEditing] = useState(false);
  const mode: AiMode = config.data?.settings.ai_mode ?? 'off';
  const noProfile = !!profile.data && !profile.data.profile;
  const noRuns = !!runs.data && !runs.data.runs.length;
  const why = runs.data ? plannerWhy(runs.data, mode) : '';
  return (
    <>
      <Region query={config} path={configPath(game)} skeleton={<Skeleton rows={2} columns={2} />} note={false}>{(data) => <AiSetting game={game} config={data} />}</Region>
      {noProfile ? (
        <section className="panel settings-section">
          <div className="panel-header"><h2>Game profile</h2>{lead ? <Button onClick={() => setEditing(true)}>Add game profile</Button> : null}</div>
          <p className="panel-body muted">{lead ? 'Not described yet.' : 'Not described yet. A team lead describes the game here.'}</p>
        </section>
      ) : <ProfilePanel path={profilePath} query={profile} onEdit={lead ? () => setEditing(true) : undefined} />}
      {noRuns ? (
        <section className="panel settings-section">
          <div className="panel-header"><h2>Planner</h2>{lead && !why ? <Button loading={planner.busy} loadingLabel="Asking…" onClick={() => void planner.ask()}>Ask the planner now</Button> : null}</div>
          <p className="panel-body muted">No planner runs yet.{why ? ` ${why}` : ''}</p>
        </section>
      ) : <PlannerRunsPanel path={runsPath} query={runs} mode={mode} planner={planner} />}
      <ProfileDialog game={game} open={editing} profile={profile.data?.profile ?? null} onClose={() => setEditing(false)} />
    </>
  );
}

const plannerWhy = (data: PlannerRuns, mode: AiMode): string => (!data.enabled ? 'The planner is off on this server.' : mode !== 'propose' ? 'Set the AI to Propose to let the planner run.' : '');

/** Asks the planner for a run now; `busy` while the request is out. */
function useAskPlanner(path: string): { busy: boolean; ask: () => Promise<void> } {
  const { toast } = useNotify();
  const [busy, setBusy] = useState(false);
  const ask = async () => {
    setBusy(true);
    try { await write(path, { method: 'POST', body: JSON.stringify({}) }); toast('The planner will look at the goals and tests shortly.'); }
    catch (error) { toast(serverMessage(errorMessage(error)), null, 'error'); }
    finally { setBusy(false); }
  };
  return { busy, ask };
}

function AiSetting({ game, config }: { game: Game; config: ConfigOverview }): ReactElement {
  const { admin } = useRoles();
  const { toast } = useNotify();
  const settings = config.settings;
  const [mode, setMode] = useState<AiMode | null>(null);
  const [runs, setRuns] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const shownMode = mode ?? settings.ai_mode;
  const shownRuns = runs ?? String(settings.agent_runs_per_day);
  const save = async () => {
    setBusy(true); setError('');
    try { await write(`${gameURL(game)}/remote-config/settings`, { method: 'PUT', body: JSON.stringify({ ai_mode: shownMode, agent_runs_per_day: Number(shownRuns) }) }); toast('AI setting saved.'); setMode(null); setRuns(null); }
    catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <section className="panel settings-section">
      <div className="panel-header"><h2>AI access</h2></div>
      {admin ? (
        <form className="panel-body xp-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
          <div className="xp-inline"><Segmented<AiMode> label="What the AI may do" value={shownMode} onChange={setMode} options={MODES} /><span className="small muted">{MODE_WORDS[shownMode]}</span></div>
          <Field label="Planner runs a day" htmlFor="ai-runs"><input id="ai-runs" type="number" min={0} max={24} value={shownRuns} disabled={shownMode !== 'propose'} onChange={(event) => setRuns(event.target.value)} /></Field>
          {error ? <FormError error={error} /> : null}
          <div><Button type="submit" variant="primary" loading={busy} loadingLabel="Saving…" disabled={mode === null && runs === null}>Save AI setting</Button></div>
        </form>
      ) : (
        <>
          <Facts rows={[['What the AI may do', `${MODES.find((item) => item.value === settings.ai_mode)?.label}: ${MODE_WORDS[settings.ai_mode]}`], ['Planner runs a day', settings.ai_mode === 'propose' ? number(settings.agent_runs_per_day) : '—']]} />
          <p className="help xp-foot">Only an admin changes what the AI may do.</p>
        </>
      )}
    </section>
  );
}

function ProfilePanel({ path, query, onEdit }: { path: string; query: UseQueryResult<ProfileRead>; onEdit?: () => void }): ReactElement {
  return (
    <section className="panel settings-section">
      <div className="panel-header"><h2 title="The planner compares games by their profile to decide which earlier results apply here.">Game profile</h2>{onEdit ? <Button onClick={onEdit}>Edit profile</Button> : null}</div>
      <Region query={query} path={path} skeleton={<Skeleton rows={3} columns={2} />} note={false}>{(data) => data.profile ? (
        <>
          <Facts rows={[
            ['Genre', data.profile.genre || '—'], ['Core loop', data.profile.core_loop || '—'], ['Sessions', data.profile.session_style || '—'],
            ['Earns from', MONETISATION[data.profile.monetisation]], ['Main countries', data.profile.countries.join(', ') || '—'], ['Devices', DEVICES[data.profile.device_tier] ?? '—'],
            ['Updated', `${data.updated_at ? whenText(data.updated_at) : '—'}${data.updated_by ? ` by ${data.updated_by}` : ''}`],
          ]} />
        </>
      ) : null}</Region>
    </section>
  );
}

const EMPTY_PROFILE: GameProfile = { genre: '', core_loop: '', session_style: '', monetisation: '', countries: [], device_tier: '', notes: '', similar: [], different: [] };

function ProfileDialog({ game, open, profile, onClose }: { game: Game; open: boolean; profile: GameProfile | null; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [form, setForm] = useState<GameProfile>(profile ?? EMPTY_PROFILE);
  const [countries, setCountries] = useState(profile?.countries ?? []);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [wasOpen, setWasOpen] = useState(open);
  if (open !== wasOpen) { setWasOpen(open); if (open) { setForm(profile ?? EMPTY_PROFILE); setCountries(profile?.countries ?? []); setError(''); } }
  const set = (patch: Partial<GameProfile>) => setForm((current) => ({ ...current, ...patch }));
  const save = async () => {
    setBusy(true); setError('');
    try { await write(`${gameURL(game)}/game-profile`, { method: 'PUT', body: JSON.stringify({ ...form, countries }) }); toast('Game profile saved.'); onClose(); }
    catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <Drawer open={open} onClose={() => { if (!busy) onClose(); }} title="Game profile"
      footer={<div className="xp-drawer-foot">
        {error ? <FormError error={error} /> : null}
        <div className="xp-drawer-actions"><Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Save profile</Button></div>
      </div>}>
      <form className="panel-form" onSubmit={(event) => event.preventDefault()}>
        <Section title="The game" need="optional">
          <div className="xp-pair">
            <Field label="Genre" htmlFor="profile-genre"><input id="profile-genre" maxLength={80} placeholder="Casual puzzle" value={form.genre} onChange={(event) => set({ genre: event.target.value })} /></Field>
            <Field label="Sessions" htmlFor="profile-sessions"><input id="profile-sessions" maxLength={80} placeholder="Short, several a day" value={form.session_style} onChange={(event) => set({ session_style: event.target.value })} /></Field>
          </div>
          <Field label="Core loop" htmlFor="profile-loop"><input id="profile-loop" maxLength={300} value={form.core_loop} onChange={(event) => set({ core_loop: event.target.value })} /></Field>
        </Section>
        <Section title="Players and money" need="optional">
          <div className="xp-pair">
            <Field label="Earns from"><Pick<GameProfile['monetisation']> plain label="Earns from" field="monetisation" value={form.monetisation} options={Object.entries(MONETISATION).map(([value, label]) => ({ value: value as GameProfile['monetisation'], label: value ? label : 'Not set' }))} onChange={(monetisation) => set({ monetisation })} /></Field>
            <Field label="Devices"><Pick<GameProfile['device_tier']> plain label="Devices" field="device_tier" value={form.device_tier} options={[{ value: '', label: 'Not set' }, ...Object.entries(DEVICES).map(([value, label]) => ({ value: value as GameProfile['device_tier'], label }))]} onChange={(device_tier) => set({ device_tier })} /></Field>
          </div>
          <Field label="Main countries"><CountryPicker game={game} label="Main countries" value={countries} onChange={setCountries} /></Field>
        </Section>
        <Section title="Notes" need="optional">
          <textarea id="profile-notes" aria-label="Notes" maxLength={2000} value={form.notes} onChange={(event) => set({ notes: event.target.value })} />
        </Section>
      </form>
    </Drawer>
  );
}

const RUN_STATUS: Record<string, 'info' | 'ok' | 'bad' | 'plain'> = { queued: 'plain', running: 'info', done: 'ok', failed: 'bad', skipped: 'plain' };

function PlannerRunsPanel({ path, query, mode, planner }: { path: string; query: UseQueryResult<PlannerRuns>; mode: AiMode; planner: { busy: boolean; ask: () => Promise<void> } }): ReactElement {
  const { lead } = useRoles();
  return (
    <section className="panel settings-section">
      <Region query={query} path={path} skeleton={<Skeleton rows={2} columns={3} />} note={false}>{(data) => {
        const why = plannerWhy(data, mode);
        return (
          <>
            <div className="panel-header"><h2>Planner runs</h2>{lead && !why ? <Button loading={planner.busy} loadingLabel="Asking…" onClick={() => void planner.ask()}>Ask the planner now</Button> : null}</div>
            {why ? <p className="xp-note">{why}</p> : null}
            {data.runs.length ? <ul className="xp-cards">{data.runs.map((run) => (
              <li key={run.id} className="xp-card">
                <div className="xp-card-head"><Tag kind={RUN_STATUS[run.status] ?? 'plain'}>{run.status}</Tag><b>{run.trigger.replace(/_/g, ' ')}</b><span className="muted small">{whenText(run.created_at)}</span></div>
                <p className="small">{run.message}</p>
                {run.error ? <p className="small error">{run.error}</p> : null}
                {run.answer ? <details className="xp-evidence"><summary>Answer</summary><p className="xp-answer-text">{run.answer}</p></details> : null}
              </li>
            ))}</ul> : null}
          </>
        );
      }}</Region>
    </section>
  );
}
