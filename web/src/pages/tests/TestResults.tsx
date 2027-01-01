// One test: the plain answer first (or, for a draft, how long it would take), then per-metric results
// (value per variant, the difference with its 95% range, the chance it is better), the slices, the
// decision for a lead, and the test's setup folded at the end.
import { Fragment, useState, type ReactElement } from 'react';
import { Link } from '@tanstack/react-router';
import { Button, Tag } from '@avn/ui';
import { errorMessage, useRead, write } from '@/api';
import { countryText, number, whenText } from '@/lib/format';
import { gamePath } from '@/lib/games';
import type { Game } from '@/lib/types';
import { ConfirmDialog, DialogShell, Empty, Heading, Skeleton, useNotify } from '@/components/feedback';
import { Field, FormError } from '@/components/forms';
import { Pick } from '@/components/Pick';
import { Share } from '@/components/Share';
import {
  METRICS, STATUS_WORDS, buyersWords, chanceText, daysRunning, differenceText, formatMetric, isMetric, metricLabel, rangeText,
  serverMessage, testSummary, valueText, whoWords,
} from '../experiments/model';
import { Facts, Fold, LEAD_ONLY, Region, testsPath, useConfig, useRoles } from '../experiments/parts';
import type { Audience, ExperimentDetail, MetricResult, Plan, Results, Room, Variant, Variable } from '../experiments/types';

import { useQueue } from './Queue';
import { SplitStart, sameVariable } from './SplitStart';
import { resultAnswer, stoppedBySafety } from './resultAnswer';

type Props = { game: Game; id: string; variables: Variable[]; audiences: Audience[]; onEdit: () => void; onDeleted: () => void };

export function TestResults({ game, id, variables, audiences, onEdit, onDeleted }: Props): ReactElement {
  const path = `${testsPath(game)}/${encodeURIComponent(id)}`;
  const query = useRead<ExperimentDetail>(path);
  const config = useConfig(game);
  const back = <Link className="xp-back" to={gamePath(game, 'tests')}>Tests</Link>;
  return (
    query.isError && /not found|doesn.t exist/i.test(errorMessage(query.error)) ? <>
      <Heading title={back} />
      <Empty title="This test doesn’t exist" action={<Link className="button" to={gamePath(game, 'tests')}>Back to tests</Link>}>It may have been a draft that was deleted.</Empty>
    </> :
    <Region query={query} path={path} skeleton={<Skeleton rows={6} columns={5} />}>{(test) => {
      const audienceName = (audienceId: string | null) => (audienceId ? audiences.find((item) => item.id === audienceId)?.name ?? 'a removed audience' : null);
      return (
        <>
          <Heading title={<>{back}<span className="xp-crumb" aria-hidden="true">/</span>{test.name}</>} actions={<Actions game={game} test={test} onEdit={onEdit} onDeleted={onDeleted} />} />
          <Answer game={game} test={test} audienceName={audienceName(test.decision?.audience_id ?? null)} />
          {test.alerts.filter((alert) => !alert.seen && alert.kind !== 'safety' && alert.kind !== 'decide').map((alert) => <p key={alert.id} className="xp-warning" role="alert">{alert.message}</p>)}
          {test.status === 'ended' || ((test.status === 'running' || test.status === 'paused') && test.results?.recommended) ? <DecidePanel game={game} test={test} audiences={audiences} /> : null}
          {test.results ? <section className="panel settings-section">
            <Fold storageKey={`avn-test-folds-${game.id}`} name={`${test.id}-statistics`} title="Statistics">
              <Statistics test={test} results={test.results} />
              {test.results.available && Object.keys(test.results.metrics).length ? <MetricsTable test={test} results={test.results} /> : null}
              {test.results.slices?.length ? <Slices test={test} results={test.results} /> : null}
            </Fold>
          </section> : null}
          <section className="panel settings-section">
            <Fold storageKey={`avn-test-folds-${game.id}`} name="setup" title="Setup" summary={testSummary(test, audienceName(test.audience_id))}>
              <Facts rows={[
                ...test.variants.map((variant, index): [string, string] => [`${variant.id}: ${variant.name}`, index === 0 && !Object.keys(variant.values).length ? 'Current values' : variantValues(variant, variables)]),
                ['Idea', test.hypothesis || '—'],
                ['Who', `${whoWords(test.share_percent, audienceName(test.audience_id), test.enrol)}${test.kind === 'bandit' ? ', self-adjusting' : ''}`],
                ...(config.data ? [['Players who buy', buyersWords(test, audiences.find((item) => item.id === test.audience_id), config.data.settings.protect_payers)] as [string, string]] : []),
                ['Goal', metricLabel(test.goal)],
                ['Safety checks', test.guardrails.map((guard) => `${metricLabel(guard.metric)} (stops it at a ${Math.round(guard.max_drop * 100)}% drop)`).join(', ') || '—'],
                ['Length', `${test.min_days} to ${test.max_days} days`],
                ...(test.status === 'running' && test.ends_at ? [['Takes new players until', whenText(test.ends_at)] as [string, string]] : []),
                ...(test.status !== 'paused' && test.results_at ? [['Final verdict', whenText(test.results_at)] as [string, string]] : []),
                ['Made by', `${test.created_by}${test.via === 'ai' ? ' (AI)' : ''}, ${whenText(test.created_at)}`],
              ]} />
            </Fold>
          </section>
        </>
      );
    }}</Region>
  );
}

const variantValues = (variant: Variant, variables: Variable[]): string => Object.entries(variant.values).map(([key, value]) => {
  const variable = variables.find((item) => item.key === key);
  return `${key} = ${valueText(value)}${variable ? ` (now ${valueText(variable.default)})` : ''}`;
}).join(', ') || '—';

/* ─── The plain answer ─── */
function Answer({ game, test, audienceName }: { game: Game; test: ExperimentDetail; audienceName: string | null }): ReactElement {
  const planBody = test.status === 'draft' ? { goal: test.goal, audience_id: test.audience_id, share_percent: test.share_percent, variants: test.variants.length, enrol: test.enrol, include_buyers: test.include_buyers, max_days: test.max_days } : undefined;
  const plan = useRead<Plan>(planBody ? `${testsPath(game)}/plan` : null, { body: planBody });
  const answer = test.status === 'draft'
    ? test.queue
      ? { lead: `Number ${test.queue.position} in the queue`, confidence: test.queue.reason ?? (plan.data?.available ? plan.data.summary : plan.data?.reason), next: test.queue.config_paused ? 'Config is paused, so the queue starts nothing.' : !test.queue.on ? 'The queue is paused.' : test.queue.reason ? 'It starts by itself after that.' : 'It starts by itself when its turn comes.' }
      : { lead: 'Ready to review', confidence: plan.data?.available ? plan.data.summary : plan.data?.reason, next: 'Start the test when the setup is ready.' }
    : resultAnswer(test, audienceName);
  const safety = stoppedBySafety(test) && !test.decision;
  return (
    <section className="panel xp-test-answer" aria-label="Answer">
      <div><Tag kind={safety ? 'bad' : test.status === 'running' || test.status === 'finishing' ? 'info' : test.status === 'ended' ? 'warn' : 'plain'}>{safety ? 'Ended' : test.queue ? 'In queue' : STATUS_WORDS[test.status]}</Tag></div>
      <h2>{answer.lead}</h2>
      {answer.confidence ? <p data-keep>{answer.confidence}</p> : null}
      {answer.next ? <p data-keep>{answer.next}</p> : null}
    </section>
  );
}

function Statistics({ test, results }: { test: ExperimentDetail; results: Results }): ReactElement {
  return <Facts rows={[
    ['Players', <span className="xp-figures">{test.variants.map((variant) => <span key={variant.id}>{variant.name} <b>{number(results.by_variant[variant.id] ?? 0)}</b></span>)}</span>],
    ...(results.exposed != null && results.players ? [['Saw the change', results.exposed ? <Share part={results.exposed} whole={results.players} unit="players" /> : <span className="muted">None reported yet</span>] as [string, ReactElement]] : []),
    ['Days', test.started_at ? number(daysRunning(test.started_at, test.ended_at)) : '—'],
    ['Updated', results.computed_at ? whenText(results.computed_at) : '—'],
  ]} />;
}

/* ─── Lifecycle actions in the heading ─── */
function Actions({ game, test, onEdit, onDeleted }: { game: Game; test: ExperimentDetail; onEdit: () => void; onDeleted: () => void }): ReactElement {
  const { lead } = useRoles();
  const { toast, toastError } = useNotify();
  const [busy, setBusy] = useState('');
  const [confirm, setConfirm] = useState<'stop' | 'delete' | 'split' | 'same' | 'extend' | null>(null);
  const queue = useQueue(game);
  const path = `${testsPath(game)}/${encodeURIComponent(test.id)}`;
  const room = useRead<Room>(lead && test.status === 'draft' ? `${path}/room` : null);
  const started = (result: { warnings?: string[]; experiment?: { ramp_until: string | null } } | undefined) => {
    toast(result?.experiment?.ramp_until ? 'Test started. It takes a smaller share on day one.' : 'Test started.');
    for (const warning of result?.warnings ?? []) toast(warning, null, 'warn');
  };
  const act = async (action: 'start' | 'pause' | 'refresh') => {
    if (action === 'start' && room.data && !room.data.fits) { setConfirm('split'); return; }
    if (action === 'start' && room.data?.same_variable && confirm !== 'same') { setConfirm('same'); return; }
    setBusy(action);
    try {
      const result = await write<{ warnings?: string[]; experiment?: { ramp_until: string | null } }>(`${path}/${action}`, { method: 'POST', body: action === 'refresh' ? undefined : JSON.stringify({ note: '' }) });
      if (action === 'start' && draft) started(result);
      else toast(action === 'start' ? 'Test resumed.' : action === 'pause' ? 'Test paused. Players keep their variant.' : 'Results updated.');
    } catch (error) { toast(serverMessage(errorMessage(error)), null, 'error'); }
    finally { setBusy(''); }
  };
  const queueOrNot = async () => {
    setBusy('queue');
    try { if (test.queue) await queue.remove(test.id, test.name, test.queue.position - 1); else await queue.add(test.id); }
    catch (error) { toastError(error); }
    finally { setBusy(''); }
  };
  const draft = test.status === 'draft';
  const active = test.status === 'running' || test.status === 'finishing' || test.status === 'paused';
  return (
    <div className="heading-actions xp-actions">
      {draft ? <><Button onClick={onEdit}>Edit</Button><Button variant="ghost" onClick={() => setConfirm('delete')}>Delete</Button></> : null}
      {lead ? <>
        {active ? <Button loading={busy === 'refresh'} loadingLabel="Working…" onClick={() => void act('refresh')}>Update results</Button> : null}
        {test.status === 'running' ? <Button onClick={() => setConfirm('extend')}>Extend</Button> : null}
        {test.status === 'running' ? <Button loading={busy === 'pause'} loadingLabel="Pausing…" onClick={() => void act('pause')}>Pause</Button> : null}
        {active ? <Button variant="danger-o" onClick={() => setConfirm('stop')}>Stop</Button> : null}
        {draft ? <Button loading={busy === 'queue'} loadingLabel="Saving…" onClick={() => void queueOrNot()}>{test.queue ? 'Remove from queue' : 'Add to queue'}</Button> : null}
        {draft || test.status === 'paused' ? <Button variant="primary" loading={busy === 'start'} loadingLabel="Starting…" disabled={room.isLoading} onClick={() => void act('start')}>{!draft ? 'Resume' : test.queue ? 'Start now' : 'Start test'}</Button> : null}
      </> : draft || active ? <span className="muted small">{LEAD_ONLY.replace('does this', 'starts and stops tests')}</span> : null}
      {room.data && !room.data.fits ? <SplitStart room={room.data} starting={test.id} open={confirm === 'split'} onClose={() => setConfirm(null)} onQueue={test.queue ? undefined : async () => { await queue.add(test.id); }}
        onStart={async (split) => {
          try { started(await write(`${path}/start`, { method: 'POST', body: JSON.stringify({ note: '', split }) })); }
          catch (caught) { void room.refetch(); throw caught; }
        }} /> : null}
      <ExtendDialog path={path} test={test} open={confirm === 'extend'} onClose={() => setConfirm(null)} />
      <ConfirmDialog open={confirm === 'same'} onClose={() => setConfirm(null)} title={`Start ${test.name} now?`} label="Start anyway"
        message={sameVariable(room.data?.same_variable)} onConfirm={() => act('start')} />
      <ConfirmDialog open={confirm === 'stop'} onClose={() => setConfirm(null)} title={`Stop ${test.name}?`} label="Stop test" danger
        message="Every player goes back to the current values on their next fetch. You can still ship a variant afterwards."
        onConfirm={async () => { await write(`${path}/stop`, { method: 'POST', body: JSON.stringify({ note: '' }) }); toast('Test stopped.'); }} />
      <ConfirmDialog open={confirm === 'delete'} onClose={() => setConfirm(null)} title={`Delete the draft ${test.name}?`} label="Delete draft" danger
        message="It has never run, so no player is affected."
        onConfirm={async () => { await write(path, { method: 'DELETE' }).catch((error: unknown) => { toastError(error); throw error; }); toast('Draft deleted.'); onDeleted(); }} />
    </div>
  );
}

function ExtendDialog({ path, test, open, onClose }: { path: string; test: ExperimentDetail; open: boolean; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [days, setDays] = useState('');
  const [why, setWhy] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const close = () => { setDays(''); setWhy(''); setError(''); onClose(); };
  const extend = async () => {
    const wanted = Number(days);
    if (!Number.isInteger(wanted) || wanted <= test.max_days || wanted > 180) { setError(`Give a whole number of days from ${test.max_days + 1} to 180.`); return; }
    if (!why.trim()) { setError('Say why it needs to run longer.'); return; }
    setBusy(true); setError('');
    try {
      await write(`${path}/extend`, { method: 'POST', body: JSON.stringify({ max_days: wanted, why }) });
      toast(`Test now runs up to ${wanted} days.`); close();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <DialogShell open={open} onOpenChange={(next) => { if (!next && !busy) close(); }} title={`Extend ${test.name}`}>
      <form className="panel-form" noValidate onSubmit={(event) => { event.preventDefault(); void extend(); }}>
        <p>It runs up to {test.max_days} days now. The test is not restarted: players keep their values and the results stay.</p>
        <Field label="New length (days)" htmlFor="extend-days"><input id="extend-days" type="number" min={test.max_days + 1} max={180} value={days} onChange={(event) => setDays(event.target.value)} /></Field>
        <Field label="Why" htmlFor="extend-why"><input id="extend-why" maxLength={2000} value={why} onChange={(event) => setWhy(event.target.value)} /></Field>
        {error ? <FormError error={error} /> : null}
        <div className="modal-actions"><Button type="button" onClick={close} disabled={busy}>Cancel</Button><Button type="submit" variant="primary" loading={busy} loadingLabel="Extending…">Extend</Button></div>
      </form>
    </DialogShell>
  );
}

/* ─── Per-metric results ─── */
function MetricsTable({ test, results }: { test: ExperimentDetail; results: Results }): ReactElement {
  const control = test.variants[0]!;
  const others = test.variants.slice(1);
  const goal = results.metrics[test.goal];
  const checks = test.guardrails.map((guard) => [guard.metric, results.metrics[guard.metric]] as const).filter((entry): entry is readonly [typeof entry[0], MetricResult] => !!entry[1]);
  const capped = Object.values(goal?.capped_at ?? {}).concat(...checks.map(([, metric]) => Object.values(metric.capped_at)));
  const columns = 1 + test.variants.length + others.length * 3;
  const row = (name: string, metric: MetricResult) => (
    <tr key={name}>
      <th scope="row" className="xp-metric">{metricLabel(name)}</th>
      {test.variants.map((variant) => <td key={variant.id} className="num" data-label={variant.name}>{cell(name, metric, variant.id)}</td>)}
      {others.map((variant) => {
        const comparison = metric.vs_control[variant.id];
        const prefix = others.length > 1 ? `${variant.id}: ` : '';
        return <Fragment key={variant.id}>
          <td className="num" data-label={`${prefix}${others.length > 1 ? 'difference' : 'Difference'}`}>{comparison ? differenceText(name, comparison.difference) : '—'}</td>
          <td className="num" data-label="95% range">{comparison ? rangeText(name, comparison.low, comparison.high) : '—'}</td>
          <td className="num" data-label="Chance better">{comparison ? chanceText(comparison.chance_better) : '—'}</td>
        </Fragment>;
      })}
    </tr>
  );
  return (
    <section className="panel">
      <div className="panel-header"><h2>Results</h2></div>
      <div className="table-wrap" tabIndex={0} role="region" aria-label="Measure comparison"><table className="xp-table xp-results xp-stack">
        <thead><tr>
          <th>Measure</th>
          {test.variants.map((variant) => <th key={variant.id} className="num">{variant.name}</th>)}
          {others.map((variant) => <Fragment key={variant.id}>
            <th className="num" title={`${variant.name} minus ${control.name}`}>{others.length > 1 ? `${variant.id}: difference` : 'Difference'}</th>
            <th className="num" title="95% of the plausible differences fall in this range">95% range</th>
            <th className="num" title={`The chance that ${variant.name} is really better than ${control.name}`}>Chance better</th>
          </Fragment>)}
        </tr></thead>
        <tbody>
          {goal ? <><tr className="xp-group-row"><th colSpan={columns} scope="colgroup">Goal</th></tr>{row(test.goal, goal)}</> : null}
          {checks.length ? <><tr className="xp-group-row"><th colSpan={columns} scope="colgroup">Safety checks</th></tr>{checks.map(([name, metric]) => row(name, metric))}</> : null}
        </tbody>
      </table></div>
      {capped.length ? <p className="help xp-foot">Revenue per player capped at ${Math.max(...capped).toFixed(2)} (the test’s top 1%), so one big spender doesn’t decide it.</p> : null}
    </section>
  );
}

/** A variant's value: a rate with the players it counts, anything else as the figure. */
function cell(name: string, metric: MetricResult, variant: string): ReactElement | string {
  const value = metric.values[variant];
  const players = metric.players[variant] ?? 0;
  if (value == null) return '—';
  if (isMetric(name) && METRICS[name].kind === 'rate') return <Share part={Math.round(value * players)} whole={players} unit="players" />;
  return formatMetric(name, value);
}

/* ─── Slices of the goal ─── */
function Slices({ test, results }: { test: ExperimentDetail; results: Results }): ReactElement {
  const names = Object.fromEntries(test.variants.map((variant) => [variant.id, variant.name]));
  return (
    <section className="panel">
      <div className="panel-header"><h2 title="The goal per platform and per country. One slice alone proves little: confirm it with a follow-up test before shipping to that group.">{metricLabel(test.goal)} by group</h2></div>
      <div className="table-wrap"><table className="xp-table xp-stack">
        <thead><tr><th>Group</th><th className="num">Players</th>{test.variants.map((variant) => <th key={variant.id} className="num">{variant.name}</th>)}<th>Best</th><th className="num">Chance better</th></tr></thead>
        <tbody>{(results.slices ?? []).map((slice) => (
          <tr key={`${slice.dimension}:${slice.value}`}>
            <td>{slice.dimension === 'country' ? (slice.value === 'unknown' ? 'Unknown country' : countryText(slice.value)) : slice.value === 'ios' ? 'iOS' : slice.value === 'android' ? 'Android' : slice.value}</td>
            <td className="num" data-label="Players">{number(slice.players)}</td>
            {test.variants.map((variant) => <td key={variant.id} className="num" data-label={variant.name}>{formatMetric(test.goal, slice.values[variant.id])}</td>)}
            <td data-label="Best">{slice.best_variant ? names[slice.best_variant] ?? slice.best_variant : '—'}</td>
            <td className="num" data-label="Chance better">{chanceText(slice.chance_better)}</td>
          </tr>
        ))}</tbody>
      </table></div>
    </section>
  );
}

/* ─── The decision: ship a variant, ship it to one audience, or keep the current values ─── */
function DecidePanel({ game, test, audiences }: { game: Game; test: ExperimentDetail; audiences: Audience[] }): ReactElement {
  const { lead } = useRoles();
  const [ship, setShip] = useState<{ variant: string; toAudience: boolean } | null>(null);
  const safety = stoppedBySafety(test);
  const recommended = safety ? test.variants[0]?.id : test.results?.recommended;
  const running = test.status !== 'ended';
  const shipping = test.variants.slice(1).map((variant) => (
    <Fragment key={variant.id}>
      <Button variant={recommended === variant.id ? 'primary' : 'default'} onClick={() => setShip({ variant: variant.id, toAudience: false })}>Ship {variant.name}</Button>
      {audiences.length ? <Button onClick={() => setShip({ variant: variant.id, toAudience: true })}>Ship {variant.name} to an audience…</Button> : null}
    </Fragment>
  ));
  return (
    <section className="panel">
      <div className="panel-header"><h2>Decide</h2></div>
      <div className="panel-body xp-decide">
        {lead ? <>
          <div className="xp-decide-row">
          {safety ? null : shipping}
          <Button variant={recommended === test.variants[0]!.id ? 'primary' : 'default'} onClick={() => setShip({ variant: test.variants[0]!.id, toAudience: false })}>Keep current values</Button>
          </div>
          {safety ? <details className="group-help"><summary>Other decisions</summary><div className="xp-decide-row">{shipping}</div></details> : null}
          {running ? <p className="help">Deciding ends the test first.</p> : null}
        </> : <p className="help">{LEAD_ONLY.replace('does this', 'decides')}</p>}
      </div>
      <ShipDialog game={game} test={test} audiences={audiences} choice={ship} onClose={() => setShip(null)} />
    </section>
  );
}

function ShipDialog({ game, test, audiences, choice, onClose }: { game: Game; test: ExperimentDetail; audiences: Audience[]; choice: { variant: string; toAudience: boolean } | null; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [audience, setAudience] = useState('');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const variant = test.variants.find((item) => item.id === choice?.variant);
  const control = choice?.variant === test.variants[0]?.id;
  const decide = async () => {
    if (choice?.toAudience && !audience) { setError('Choose the audience that gets it.'); return; }
    setBusy(true); setError('');
    try {
      await write(`${testsPath(game)}/${encodeURIComponent(test.id)}/decide`, { method: 'POST', body: JSON.stringify({ variant: choice!.variant, audience_id: choice!.toAudience ? audience : null, note }) });
      toast(control ? 'Decided: current values kept.' : 'Shipped and published.'); setNote(''); setAudience(''); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  const title = control ? 'Keep the current values?' : choice?.toAudience ? `Ship ${variant?.name ?? ''} to one audience?` : `Ship ${variant?.name ?? ''} to everyone?`;
  return (
    <DialogShell open={!!choice} onOpenChange={(next) => { if (!next && !busy) onClose(); }} title={title}>
      <p>{control ? 'Nothing changes for players. The test closes and leaves a learning.' : choice?.toAudience ? 'Its values become an override for that audience and are published now.' : 'Its values become the new defaults and are published now.'}</p>
      {variant && !control ? <p className="small">{Object.entries(variant.values).map(([key, value]) => `${key} = ${valueText(value)}`).join(', ')}</p> : null}
      {choice?.toAudience ? <Field label="Audience"><Pick label="Audience" field="audience" value={audience} searchLabel="Search audiences" options={[{ value: '', label: 'Choose…' }, ...audiences.map((item) => ({ value: item.id, label: item.name }))]} onChange={setAudience} /></Field> : null}
      <Field label="Note" htmlFor="ship-note"><input id="ship-note" maxLength={2000} value={note} onChange={(event) => setNote(event.target.value)} /></Field>
      {error ? <FormError error={error} /> : null}
      <div className="modal-actions"><Button onClick={onClose} disabled={busy}>Cancel</Button><Button variant="primary" loading={busy} loadingLabel="Working…" onClick={() => void decide()}>{control ? 'Keep current values' : 'Ship'}</Button></div>
    </DialogShell>
  );
}
