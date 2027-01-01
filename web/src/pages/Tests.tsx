// Tests (A/B tests): alerts first, then the tests grouped as running, to decide, drafts and past. One test
// opens as its results page (?test=ID); New test (?new=1) and editing a draft (?edit=ID) are guided steps.
// The AI tabs (inbox, goals, learnings, setup) sit beside the list.
import { useState, type ReactElement } from 'react';
import { Link, useNavigate, useSearch } from '@tanstack/react-router';
import { Button, Tag } from '@avn/ui';
import { errorMessage, useRead, write } from '@/api';
import { number, whenText } from '@/lib/format';
import { gamePath, gameURL } from '@/lib/games';
import type { Game } from '@/lib/types';
import { Empty, Heading, Skeleton, useNotify } from '@/components/feedback';
import { STATE_TAGS, STATUS_WORDS, daysRunning, decisionWords, groupTests, metricLabel, serverMessage, whoWords } from './experiments/model';
import { RemoteConfigGate, Region, Tabs, audiencesPath, configPath, testsPath, useAudiences, useConfig, useRoles, useTab } from './experiments/parts';
import type { Audience, Experiment, ExperimentDetail, ExperimentList, Inbox, Variable } from './experiments/types';
import { stoppedBySafety } from './tests/resultAnswer';
import { NewTest } from './tests/NewTest';
import { QueuePanel, useQueue } from './tests/Queue';
import { TestResults } from './tests/TestResults';
import { GoalsView, InboxView, LearningsView, SetupView } from './tests/Ai';
import { Swap } from '@/components/panels';

const TABS = ['tests', 'inbox', 'goals', 'learnings', 'setup'] as const;
type Tab = (typeof TABS)[number];
type Search = { test?: string; new?: string; edit?: string };

export function TestsPage({ game }: { game: Game }): ReactElement {
  return <RemoteConfigGate game={game} title="Tests"><TestsBody game={game} /></RemoteConfigGate>;
}

function TestsBody({ game }: { game: Game }): ReactElement {
  const search = useSearch({ strict: false }) as Search;
  const navigate = useNavigate();
  const open = (next: Search) => void navigate({ to: gamePath(game, 'tests'), search: next });
  const config = useConfig(game);
  const audienceQuery = useAudiences(game);
  const audiences = audienceQuery.data?.audiences ?? [];
  const variables = config.data?.variables ?? [];
  if (search.new || search.edit) return (
    <Region query={config} path={configPath(game)} note={false}>
      {() => <Region query={audienceQuery} path={audiencesPath(game)} note={false}>
        {() => <Editor key={search.edit ?? 'new'} game={game} id={search.edit ?? null} variables={variables} audiences={audiences} open={open} />}
      </Region>}
    </Region>
  );
  if (search.test) return <TestResults key={search.test} game={game} id={search.test} variables={variables} audiences={audiences} onEdit={() => open({ edit: search.test })} onDeleted={() => open({})} />;
  return <Overview game={game} audiences={audiences} open={open} />;
}

function Editor({ game, id, variables, audiences, open }: { game: Game; id: string | null; variables: Variable[]; audiences: Audience[]; open: (next: Search) => void }): ReactElement {
  const path = id ? `${testsPath(game)}/${encodeURIComponent(id)}` : null;
  const query = useRead<ExperimentDetail>(path);
  const back = <Link className="xp-back" to={gamePath(game, 'tests')} search={id ? { test: id } : {}}>{id ? query.data?.name ?? 'Test' : 'Tests'}</Link>;
  const body = (editing: ExperimentDetail | null) => (
    <>
      <Heading title={<>{back}<span className="xp-crumb" aria-hidden="true">/</span>{editing ? 'Edit draft' : 'New test'}</>} />
      <NewTest game={game} variables={variables} audiences={audiences} editing={editing} onSaved={(saved) => open({ test: saved })} onCancel={() => open(id ? { test: id } : {})} />
    </>
  );
  if (!path) return body(null);
  return <Region query={query} path={path} skeleton={<Skeleton rows={5} columns={3} />}>{(test) => test.status === 'draft' ? body(test) : (
    <><Heading title={back} /><Empty title="Only a draft can be edited">This test has started; its setup stays as it ran.</Empty></>
  )}</Region>;
}

function Overview({ game, audiences, open }: { game: Game; audiences: Audience[]; open: (next: Search) => void }): ReactElement {
  const [tab, setTab] = useTab<Tab>(game, 'tests', TABS, 'tests');
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  const path = testsPath(game);
  const query = useRead<ExperimentList>(path);
  const inbox = useRead<Inbox>(`${gameURL(game)}/experiment-inbox`);
  const config = useConfig(game);
  const tests = query.data?.experiments ?? [];
  const waiting = inbox.data?.proposals.filter((item) => item.status === 'pending').length ?? 0;
  return (
    <>
      <Heading title="Tests" actions={tab === 'goals' ? <span ref={setSlot} className="heading-slot" />
        : tab === 'tests' && config.data?.variables.length ? <Button variant="primary" icon="plus" onClick={() => open({ new: '1' })}>New test</Button> : null} />
      <Tabs label="Tests" active={tab} onChange={setTab} tabs={[
        { key: 'tests', title: 'All tests' },
        { key: 'inbox', title: 'Inbox', count: waiting },
        { key: 'goals', title: 'Goals' },
        { key: 'learnings', title: 'Learnings' },
        { key: 'setup', title: 'AI setup' },
      ]} />
      <div role="tabpanel" aria-labelledby={`tab-Tests-${tab}`} className="xp-tabpanel">
        <Swap id={tab} className="xp-tabpanel">
        {tab === 'tests' ? <Region query={query} path={path} skeleton={<Skeleton rows={5} columns={5} />}>{(data) => <TestList game={game} data={data} audiences={audiences} hasVariables={!!config.data?.variables.length} />}</Region> : null}
        {tab === 'inbox' ? <Region query={inbox} path={`${gameURL(game)}/experiment-inbox`} skeleton={<Skeleton rows={3} columns={2} />} note={false}>{(data) => <InboxView game={game} inbox={data} tests={tests} audiences={audiences} />}</Region> : null}
        {tab === 'goals' ? <GoalsView game={game} audiences={audiences} slot={slot} /> : null}
        {tab === 'learnings' ? <LearningsView game={game} config={config.data} audiences={audiences} /> : null}
        {tab === 'setup' ? <SetupView game={game} /> : null}
        </Swap>
      </div>
    </>
  );
}

const GROUPS: Array<{ key: keyof ReturnType<typeof groupTests>; title: string }> = [
  { key: 'decide', title: 'To decide' },
  { key: 'drafts', title: 'Drafts' },
  { key: 'past', title: 'Past' },
];

function TestList({ game, data, audiences, hasVariables }: { game: Game; data: ExperimentList; audiences: Audience[]; hasVariables: boolean }): ReactElement {
  const { lead } = useRoles();
  const { toast } = useNotify();
  const [busy, setBusy] = useState(false);
  const queued = new Set(data.queue.items.map((item) => item.id));
  const groups = groupTests(data.experiments.filter((test) => !queued.has(test.id)));
  const unseen = data.alerts.filter((alert) => !alert.seen);
  const names = Object.fromEntries(data.experiments.map((test) => [test.id, test.name]));
  const audienceNames = Object.fromEntries(audiences.map((item) => [item.id, item.name]));
  const seen = async () => {
    setBusy(true);
    try { await write(`${testsPath(game)}/alerts/seen`, { method: 'POST' }); }
    catch (error) { toast(serverMessage(errorMessage(error)), null, 'error'); }
    finally { setBusy(false); }
  };
  const group = ({ key, title }: (typeof GROUPS)[number]) => (
    <section key={key} className="panel">
      <div className="panel-header"><h2>{title} <span className="count">{groups[key].length}</span></h2></div>
      <div className="table-wrap"><table className="xp-table xp-stack">
        <thead><tr><th>Test</th><th>Goal</th><th>Who</th>{key === 'drafts' ? lead ? <th><span className="sr-only">Queue</span></th> : null : <><th>{key === 'past' ? 'Outcome' : 'Answer so far'}</th><th className="num">Players</th><th className="num">Days</th></>}</tr></thead>
        <tbody>{groups[key].map((test) => <TestRow key={test.id} game={game} test={test} draft={key === 'drafts'} audience={test.audience_id ? audienceNames[test.audience_id] ?? 'Removed audience' : null} audienceNames={audienceNames} />)}</tbody>
      </table></div>
    </section>
  );
  if (!data.experiments.length) return (
    <Empty title="No tests yet" action={hasVariables ? undefined : <Link className="button" to={gamePath(game, 'config')}>Open Config</Link>}>
      {hasVariables ? 'Create a test to compare Config values.' : 'Add a variable in Config to create a test.'}
    </Empty>
  );
  return (
    <>
      {unseen.length ? (
        <section className="panel xp-alerts" aria-label="Alerts">
          <div className="panel-header"><h2>{number(unseen.length)} alert{unseen.length === 1 ? '' : 's'}</h2><Button loading={busy} loadingLabel="Marking…" onClick={() => void seen()}>Mark as seen</Button></div>
          <ul className="xp-alert-list">{unseen.map((alert) => (
            <li key={alert.id}><Tag kind={alert.kind === 'decide' ? 'ok' : alert.kind === 'max_days' ? 'warn' : 'bad'}>{ALERT_WORDS[alert.kind] ?? alert.kind}</Tag>{' '}
              {alert.experiment_id ? <Link to={gamePath(game, 'tests')} search={{ test: alert.experiment_id }}>{names[alert.experiment_id] ?? 'A removed test'}</Link> : null}{alert.experiment_id ? ': ' : ''}{alert.message} <span className="muted small">{whenText(alert.at)}</span></li>
          ))}</ul>
        </section>
      ) : null}
      {groups.running.length ? group({ key: 'running', title: 'Running' }) : null}
      <QueuePanel game={game} queue={data.queue} tests={data.experiments} />
      {GROUPS.filter((item) => groups[item.key].length).map(group)}
    </>
  );
}

const ALERT_WORDS: Record<string, string> = { safety: 'Safety check', sample_ratio: 'Uneven split', decide: 'Ready', max_days: 'Out of time' };

function TestRow({ game, test, draft, audience, audienceNames }: { game: Game; test: Experiment; draft: boolean; audience: string | null; audienceNames: Record<string, string> }): ReactElement {
  const decidedFor = test.decision?.audience_id ? audienceNames[test.decision.audience_id] : null;
  const safety = stoppedBySafety(test);
  const state = safety ? { kind: 'bad' as const, label: 'Stopped by safety' } : test.state ? STATE_TAGS[test.state] : null;
  const days = test.started_at ? daysRunning(test.started_at, test.ended_at) : null;
  return (
    <tr>
      <td><Link className="xp-name" to={gamePath(game, 'tests')} search={{ test: test.id }}>{test.name}</Link>{test.via === 'ai' ? <> <Tag kind="accent">AI</Tag></> : null}{test.status === 'paused' ? <> <Tag kind="warn">{STATUS_WORDS.paused}</Tag></> : null}{test.status === 'finishing' && test.state !== 'finishing' && !safety ? <> <Tag kind="info">{STATUS_WORDS.finishing}</Tag></> : null}</td>
      <td data-label="Goal">{metricLabel(test.goal)}</td>
      <td data-label="Who">{whoWords(test.share_percent, audience, test.enrol)}</td>
      {draft ? <QueueCell game={game} test={test} /> : <>
      <td className="xp-detail" data-label={test.status === 'decided' ? 'Outcome' : 'Answer so far'} title={test.decision || safety ? undefined : test.summary ?? undefined}><span>{test.decision ? decisionWords(test.decision, Object.fromEntries(test.variants.map((variant) => [variant.id, variant.name])), decidedFor) : <>{state ? <><Tag kind={state.kind}>{state.label}</Tag> </> : null}{safety ? null : test.summary ?? (state ? null : '—')}</>}</span></td>
      <td className="num" data-label="Players">{test.players == null ? '—' : number(test.players)}</td>
      <td className="num" data-label="Days">{days == null ? '—' : number(days)}</td>
      </>}
    </tr>
  );
}

function QueueCell({ game, test }: { game: Game; test: Experiment }): ReactElement | null {
  const { lead } = useRoles();
  const { toastError } = useNotify();
  const { add } = useQueue(game);
  const [busy, setBusy] = useState(false);
  if (!lead) return null;
  return <td className="xp-row-action"><Button size="sm" aria-label={`Add to queue: ${test.name}`} loading={busy} loadingLabel="Adding…" onClick={() => { setBusy(true); void add(test.id).catch(toastError).finally(() => setBusy(false)); }}>Add to queue</Button></td>;
}
