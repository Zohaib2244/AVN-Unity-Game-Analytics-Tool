// Config (Remote Config): what players get now and what is waiting to be published first, then the views
// as tabs: variables, overrides (first match wins), variable requests, version history with the change log,
// delivery health, and the protection and kill-switch settings. Members edit the draft; a lead publishes.
import { useState, type ReactElement } from 'react';
import { createPortal } from 'react-dom';
import { Link } from '@tanstack/react-router';
import { Button, Segmented, Tag } from '@avn/ui';
import { errorMessage, useRead, write } from '@/api';
import { useSession } from '@/app/session';
import { displayDate, number, whenText } from '@/lib/format';
import type { Game } from '@/lib/types';
import { ConfirmDelete, ConfirmDialog, DialogShell, Empty, Heading, Skeleton, useNotify } from '@/components/feedback';
import { CountryPicker } from '@/components/CountryPicker';
import { Field, FormError } from '@/components/forms';
import { Swap } from '@/components/panels';
import { Share } from '@/components/Share';
import { actionWords, auditDetail, auditTarget, boundsText, changeWords, serverMessage, targetingWords, typeLabel, valueText } from './experiments/model';
import { Switch } from './experimental/parts';
import { Facts, LEAD_ONLY, Region, RemoteConfigGate, Tabs, configPath, useAudiences, useConfig, useRoles, useTab } from './experiments/parts';
import type { Audience, AuditRow, ConfigHealth, ConfigOverview, ConfigSettings, ConfigVersion, Override, Variable, VariableRequest } from './experiments/types';
import { OverrideDrawer, VariableDrawer } from './config/editors';

const TABS = ['variables', 'overrides', 'requests', 'history', 'delivery', 'settings'] as const;
type Tab = (typeof TABS)[number];
const SHOWN_CHANGES = 6;
const NO_AUDIENCES: Audience[] = [];

export function ConfigPage({ game }: { game: Game }): ReactElement {
  return <RemoteConfigGate game={game} title="Config"><ConfigBody game={game} /></RemoteConfigGate>;
}

function ConfigBody({ game }: { game: Game }): ReactElement {
  const query = useConfig(game);
  const audiences = useAudiences(game).data?.audiences ?? NO_AUDIENCES;
  const [tab, setTab] = useTab<Tab>(game, 'config', TABS, 'variables');
  // Where the open tab puts its Add button: beside the page title, as on Audiences and Tests.
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  return (
    <>
      <Heading title="Config" actions={<span ref={setSlot} className="heading-slot" />} />
      <Region query={query} path={configPath(game)} skeleton={<Skeleton rows={6} columns={5} />}>{(data) => {
        const pending = data.requests.filter((item) => item.status === 'requested').length;
        return (
          <>
            <StatusPanel game={game} data={data} />
            <Tabs label="Config" active={tab} onChange={setTab} tabs={[
              { key: 'variables', title: 'Variables', count: data.variables.length },
              { key: 'overrides', title: 'Overrides', count: data.overrides.length },
              { key: 'requests', title: 'Requests', count: pending },
              { key: 'history', title: 'Versions' },
              { key: 'delivery', title: 'Delivery' },
              { key: 'settings', title: 'Settings' },
            ]} />
            <div role="tabpanel" aria-labelledby={`tab-Config-${tab}`} className="xp-tabpanel">
              <Swap id={tab} className="xp-tabpanel">
                {tab === 'variables' ? <Variables game={game} data={data} slot={slot} /> : null}
                {tab === 'overrides' ? <Overrides game={game} data={data} audiences={audiences} goTo={setTab} slot={slot} /> : null}
                {tab === 'requests' ? <Requests game={game} requests={data.requests} slot={slot} /> : null}
                {tab === 'history' ? <History game={game} current={data.published_version} /> : null}
                {tab === 'delivery' ? <Delivery game={game} /> : null}
                {tab === 'settings' ? <><TestLimits game={game} settings={data.settings} /><Settings game={game} settings={data.settings} /></> : null}
              </Swap>
            </div>
          </>
        );
      }}</Region>
    </>
  );
}

/* ─── What players get now, and what is waiting to be published ─── */
function StatusPanel({ game, data }: { game: Game; data: ConfigOverview }): ReactElement {
  const { lead } = useRoles();
  const { toast } = useNotify();
  const [publishing, setPublishing] = useState(false);
  const [all, setAll] = useState(false);
  const [reviving, setReviving] = useState(false);
  const versions = useRead<ConfigVersion[]>(`${configPath(game)}/versions`);
  const live = versions.data?.find((item) => item.version === data.published_version);
  const changes = data.unpublished;
  const now = data.published_version
    ? `Players get version ${data.published_version}${live ? `, published ${whenText(live.published_at)} by ${live.actor}` : ''}.`
    : 'Nothing is published yet, so games use the values built into them.';
  return (
    <section className="panel xp-status" aria-label="Published config">
      {data.settings.kill ? (
        <div className="xp-kill" role="alert">
          <span><Tag kind="bad">Config paused</Tag> This game uses its built-in values.</span>
          {lead ? <Button onClick={() => setReviving(true)}>Send config again</Button> : null}
        </div>
      ) : null}
      {changes.length ? <>
        <div className="panel-header">
          <h2>{number(changes.length)} unpublished change{changes.length === 1 ? '' : 's'}</h2>
          {lead ? <Button variant="primary" onClick={() => setPublishing(true)}>Publish</Button> : <span className="muted small">{LEAD_ONLY.replace('does this', 'publishes')}</span>}
        </div>
        <div className="panel-body xp-status-body">
          {all ? <ul className="xp-changes">{changes.map((change, index) => <li key={index}>{changeWords(change)}</li>)}</ul>
            : <p className="xp-changes-line" title={changes.map(changeWords).join('\n')}>{changes.slice(0, SHOWN_CHANGES).map(changeWords).join(' · ')}</p>}
          <p className="xp-now">{now} {changes.length > 1 ? <button type="button" className="link-button" onClick={() => setAll(!all)}>{all ? 'Show as one line' : 'List the changes'}</button> : null}</p>
        </div>
      </> : <p className="answer-line xp-answer">{now} Nothing is waiting to be published.</p>}
      <PublishDialog game={game} open={publishing} data={data} onClose={() => setPublishing(false)} />
      <ConfirmDialog open={reviving} onClose={() => setReviving(false)} title="Send config again?" label="Send config again"
        message="This game gets the published values again on its next fetch."
        onConfirm={async () => { await write(`${configPath(game)}/settings`, { method: 'PUT', body: JSON.stringify({ kill: false }) }); toast('Config sent again.'); }} />
    </section>
  );
}

function PublishDialog({ game, open, data, onClose }: { game: Game; open: boolean; data: ConfigOverview; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const publish = async () => {
    setBusy(true); setError('');
    try {
      const result = await write<{ version: number }>(`${configPath(game)}/publish`, { method: 'POST', body: JSON.stringify({ note, expected_version: data.published_version ?? 0 }) });
      toast(`Version ${result.version} published.`); setNote(''); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <DialogShell open={open} onOpenChange={(next) => { if (!next && !busy) onClose(); }} title={`Publish version ${(data.published_version ?? 0) + 1}`}>
      <ul className="xp-changes">{data.unpublished.map((change, index) => <li key={index}>{changeWords(change)}</li>)}</ul>
      <Field label="Note" htmlFor="publish-note"><input id="publish-note" maxLength={2000} value={note} placeholder="What and why" onChange={(event) => setNote(event.target.value)} /></Field>
      {error ? <FormError error={error} /> : null}
      <div className="modal-actions"><Button onClick={onClose} disabled={busy}>Cancel</Button><Button variant="primary" loading={busy} loadingLabel="Publishing…" onClick={() => void publish()}>Publish</Button></div>
    </DialogShell>
  );
}

/* ─── Variables ─── */
type Slot = HTMLElement | null;
const inSlot = (slot: Slot, node: ReactElement) => (slot ? createPortal(node, slot) : null);

function Variables({ game, data, slot }: { game: Game; data: ConfigOverview; slot: Slot }): ReactElement {
  const { lead } = useRoles();
  const [editing, setEditing] = useState<Variable | null | undefined>(undefined);
  const builds = data.builds;
  const knowing = (key: string) => builds.filter((build) => build.keys.includes(key));
  const buildName = (build: ConfigOverview['builds'][number]) => [build.platform === 'ios' ? 'iOS' : build.platform === 'android' ? 'Android' : build.platform, build.app_version, build.build ? `(${build.build})` : ''].filter(Boolean).join(' ');
  return (
    <>
      {data.variables.length ? (
        <section className="panel">
          {inSlot(slot, <Button variant="primary" icon="plus" onClick={() => setEditing(null)}>Add variable</Button>)}
        <div className="table-wrap"><table className="xp-table xp-stack">
          <thead><tr><th>Key</th><th>Default</th><th>Type</th><th>Bounds</th><th>Applies</th>{builds.length ? <th className="num" title="Builds whose manifest lists this key">Builds</th> : null}</tr></thead>
          <tbody>{data.variables.map((variable) => {
            const found = knowing(variable.key);
            return (
              <tr key={variable.key}>
                <td><button type="button" className="link-button xp-key" title={variable.description || undefined} onClick={() => setEditing(variable)}>{variable.key}</button></td>
                <td className="xp-value" data-label="Default" title={valueText(variable.default)}>{valueText(variable.default)}</td>
                <td data-label="Type">{typeLabel(variable)}</td>
                <td data-label="Bounds">{boundsText(variable)}</td>
                <td data-label="Applies">{variable.live ? 'Live' : 'At launch'}</td>
                {builds.length ? <td className="num" data-label="Builds" title={found.map(buildName).join(', ') || 'No build reads it yet'}>{number(found.length)} of {number(builds.length)}</td> : null}
              </tr>
            );
          })}</tbody>
        </table></div>
        {!builds.length ? <p className="help xp-foot">No build has reported which variables it reads yet.</p> : null}
        </section>
      ) : <Empty title="No variables yet" action={<Button variant="primary" icon="plus" onClick={() => setEditing(null)}>Add variable</Button>}>Add the values the game should read from here.</Empty>}
      <VariableDrawer game={game} open={editing !== undefined} variable={editing ?? null} lead={lead} onClose={() => setEditing(undefined)} />
    </>
  );
}

/* ─── Overrides: ordered, the first that matches a player wins ─── */
function Overrides({ game, data, audiences, goTo, slot }: { game: Game; data: ConfigOverview; audiences: Audience[]; goTo: (tab: Tab) => void; slot: Slot }): ReactElement {
  const { toast, toastError } = useNotify();
  const [editing, setEditing] = useState<Override | null | undefined>(undefined);
  const [moving, setMoving] = useState(false);
  const names = Object.fromEntries(audiences.map((item) => [item.id, item.name]));
  const move = async (index: number, step: number) => {
    const ids = data.overrides.map((item) => item.id);
    const [moved] = ids.splice(index, 1);
    ids.splice(index + step, 0, moved!);
    setMoving(true);
    try { await write(`${configPath(game)}/override-order`, { method: 'PUT', body: JSON.stringify({ ids }) }); toast('Order saved. Publish to send it.'); }
    catch (error) { toastError(error); }
    finally { setMoving(false); }
  };
  return (
    <>
      {data.overrides.length ? (
        <section className="panel">
          {inSlot(slot, <Button variant="primary" icon="plus" onClick={() => setEditing(null)}>Add override</Button>)}
        <div className="table-wrap"><table className="xp-table xp-stack">
          <thead><tr><th className="num" title="Checked from the top. The first override that matches a player sets the value.">Order</th><th>Variable</th><th>Value</th><th>Who gets it</th><th>State</th><th><span className="sr-only">Move</span></th></tr></thead>
          <tbody>{data.overrides.map((override, index) => (
            <tr key={override.id}>
              <td className="num" data-label="Order">{index + 1}</td>
              <td data-label="Variable"><button type="button" className="link-button xp-key" title={override.note || undefined} onClick={() => setEditing(override)}>{override.key}</button></td>
              <td className="xp-value" data-label="Value" title={valueText(override.value)}>{valueText(override.value)}</td>
              <td data-label="Who gets it">{targetingWords(override, override.audience_id ? names[override.audience_id] : null)}</td>
              <td data-label="State">{override.enabled ? 'On' : <span className="muted">Off</span>}</td>
              <td className="xp-move">
                <button type="button" className="icon-button" aria-label={`Move up: ${override.key}`} title="Move up" disabled={!index || moving} onClick={() => void move(index, -1)}><span aria-hidden="true">↑</span></button>
                <button type="button" className="icon-button" aria-label={`Move down: ${override.key}`} title="Move down" disabled={index === data.overrides.length - 1 || moving} onClick={() => void move(index, 1)}><span aria-hidden="true">↓</span></button>
              </td>
            </tr>
          ))}</tbody>
        </table></div>
        </section>
      ) : data.variables.length
        ? <Empty title="No overrides yet" action={<Button variant="primary" icon="plus" onClick={() => setEditing(null)}>Add override</Button>}>Give a platform, country or version its own value.</Empty>
        : <Empty title="No overrides yet" action={<Button onClick={() => goTo('variables')}>Go to Variables</Button>}>An override changes a variable. Add one first.</Empty>}
      <OverrideDrawer game={game} open={editing !== undefined} override={editing ?? null} variables={data.variables} audiences={audiences} onClose={() => setEditing(undefined)} />
    </>
  );
}

/* ─── Variable requests: wanted by a person or the AI, not in a build yet ─── */
const REQUEST_STATUS: Record<VariableRequest['status'], [string, 'info' | 'ok' | 'plain' | 'new']> = { requested: ['Waiting', 'new'], accepted: ['Accepted, not in a build yet', 'info'], live: ['In a build', 'ok'], declined: ['Declined', 'plain'] };

function Requests({ game, requests, slot }: { game: Game; requests: VariableRequest[]; slot: Slot }): ReactElement {
  const { lead } = useRoles();
  const { toast, toastError } = useNotify();
  const [asking, setAsking] = useState(false);
  const [declining, setDeclining] = useState<VariableRequest | null>(null);
  const [note, setNote] = useState('');
  const decide = async (request: VariableRequest, status: 'accepted' | 'declined', reason = '') => {
    await write(`${configPath(game)}/requests/${request.id}/decision`, { method: 'POST', body: JSON.stringify({ status, note: reason }) });
    toast(status === 'accepted' ? `${request.key} accepted. It is in the draft now.` : `${request.key} declined.`);
  };
  return (
    <>
      {requests.length ? (
        <section className="panel">
          {inSlot(slot, <Button variant="primary" icon="plus" onClick={() => setAsking(true)}>Request a variable</Button>)}
        <ul className="xp-cards">{requests.map((request) => {
          const [label, kind] = REQUEST_STATUS[request.status];
          return (
            <li key={request.id} className="xp-card">
              <div className="xp-card-head"><code>{request.key}</code><Tag kind={kind}>{label}</Tag>{request.via === 'ai' ? <Tag kind="accent">AI</Tag> : null}<span className="muted small">{request.requested_by} · {whenText(request.created_at)}</span></div>
              <p className="small">{typeLabel({ type: request.spec.type, allowed: request.spec.allowed ?? null })}, default {valueText(request.spec.default)}{request.spec.live ? ', live' : ''}</p>
              {request.where_used ? <p className="small"><b>Where:</b> {request.where_used}</p> : null}
              {request.why ? <p className="small"><b>Why:</b> {request.why}</p> : null}
              {request.note ? <p className="small muted">{request.decided_by}: {request.note}</p> : null}
              {request.status === 'requested' ? (lead
                ? <div className="xp-card-actions"><Button onClick={() => setDeclining(request)}>Decline</Button><Button onClick={() => void decide(request, 'accepted').catch(toastError)}>Accept</Button></div>
                : <p className="muted small">{LEAD_ONLY.replace('does this', 'accepts requests')}</p>) : null}
            </li>
          );
        })}</ul>
        </section>
      ) : <Empty title="No requests yet" action={<Button variant="primary" icon="plus" onClick={() => setAsking(true)}>Request a variable</Button>}>Ask for a variable a build doesn’t have yet.</Empty>}
      <VariableDrawer game={game} open={asking} variable={null} request lead={lead} onClose={() => setAsking(false)} />
      <ConfirmDialog open={!!declining} onClose={() => { setDeclining(null); setNote(''); }} title={`Decline ${declining?.key ?? ''}?`} label="Decline"
        message={<><label htmlFor="decline-note">Reason</label><input id="decline-note" className="xp-wide" value={note} maxLength={2000} onChange={(event) => setNote(event.target.value)} /></>}
        onConfirm={async () => { await decide(declining!, 'declined', note); setNote(''); }} />
    </>
  );
}

/* ─── Versions and the change log ─── */
function History({ game, current }: { game: Game; current: number | null }): ReactElement {
  const { lead } = useRoles();
  const { toast } = useNotify();
  const versions = useRead<ConfigVersion[]>(`${configPath(game)}/versions`);
  const audit = useRead<AuditRow[]>(`${configPath(game)}/audit`);
  const [restoring, setRestoring] = useState<ConfigVersion | null>(null);
  if (versions.data && audit.data && !versions.data.length && !audit.data.length) return (
    <Empty title="Nothing published yet">Add a variable, then publish. Versions and every edit are listed here.</Empty>
  );
  return (
    <>
      <section className="panel">
        <div className="panel-header"><h2>Versions</h2></div>
        <Region query={versions} path={`${configPath(game)}/versions`} skeleton={<Skeleton rows={3} columns={4} />} note={false}>{(rows) => rows.length ? (
          <div className="table-wrap"><table className="xp-table xp-stack">
            <thead><tr><th className="num">Version</th><th>Published</th><th>By</th><th>Note</th><th><span className="sr-only">Restore</span></th></tr></thead>
            <tbody>{rows.map((row) => (
              <tr key={row.version}>
                <td className="num" data-label="Version">{row.version}</td>
                <td data-label="Published" title={displayDate(row.published_at)}>{whenText(row.published_at)}</td>
                <td data-label="By">{row.actor}</td>
                <td data-label="Note">{row.note || '—'}</td>
                <td className="xp-row-action">{row.version === current ? <Tag kind="ok">Live</Tag> : lead ? <Button size="sm" onClick={() => setRestoring(row)}>Restore</Button> : null}</td>
              </tr>
            ))}</tbody>
          </table></div>
        ) : <div className="panel-body"><p className="help">Nothing published yet. Add a variable, then publish.</p></div>}</Region>
      </section>
      <section className="panel">
        <div className="panel-header"><h2>Change log</h2></div>
        <Region query={audit} path={`${configPath(game)}/audit`} skeleton={<Skeleton rows={4} columns={4} />} note={false}>{(rows) => rows.length ? (
          <div className="table-wrap"><table className="xp-table xp-stack">
            <thead><tr><th>When</th><th>Who</th><th>What</th><th>Details</th></tr></thead>
            <tbody>{rows.map((row) => {
              const detail = [auditTarget(row), auditDetail(row), row.reason].filter(Boolean).join(' · ');
              return (
                <tr key={row.id}>
                  <td data-label="When" title={displayDate(row.at)}>{whenText(row.at)}</td>
                  <td data-label="Who"><span>{row.actor}{row.via === 'ai' ? <> <Tag kind="accent">AI</Tag></> : row.via === 'system' ? <> <Tag kind="plain">System</Tag></> : null}</span></td>
                  <td data-label="What">{actionWords(row.action)}</td>
                  <td className="xp-detail xp-wrap" data-label="Details">{detail || '—'}</td>
                </tr>
              );
            })}</tbody>
          </table></div>
        ) : <div className="panel-body"><p className="help">No changes yet. Every edit to config is logged here.</p></div>}</Region>
      </section>
      <ConfirmDialog open={!!restoring} onClose={() => setRestoring(null)} title={`Restore version ${restoring?.version ?? ''}?`} label="Restore"
        message="Its values become a new version, and players get them on their next fetch. Your unpublished changes stay in the draft."
        onConfirm={async () => { const result = await write<{ version: number }>(`${configPath(game)}/rollback`, { method: 'POST', body: JSON.stringify({ version: restoring!.version }) }); toast(`Version ${restoring!.version} restored as version ${result.version}.`); }} />
    </>
  );
}

/* ─── Delivery health ─── */
const DAYS = [{ value: '7', label: '7 days' }, { value: '14', label: '14 days' }, { value: '30', label: '30 days' }];
const SOURCE_WORDS: Record<string, string> = { fresh: 'Fresh from the server', cached: 'Cached on the device', default: 'Built-in defaults' };

function Delivery({ game }: { game: Game }): ReactElement {
  const [days, setDays] = useState('7');
  const path = `${configPath(game)}/health?days=${days}`;
  const query = useRead<ConfigHealth>(path);
  return (
    <Region query={query} path={path} skeleton={<Skeleton rows={4} columns={3} />}>{(health) => {
      const sources = Object.entries(health.sources).sort((a, b) => b[1] - a[1]);
      const reasons = Object.entries(health.failure_reasons).sort((a, b) => b[1] - a[1]);
      const versions = Object.entries(health.by_app_version).sort((a, b) => (b[1].applied + b[1].failed) - (a[1].applied + a[1].failed));
      return (
        <>
          <div className="xp-answer-row"><p className="answer-line">{health.summary}{health.published_version == null ? ' Add a variable and publish it first.' : ''}</p><Segmented label="Days" value={days} onChange={setDays} options={DAYS} /></div>
          {health.tests_missing_keys.map((item) => <p key={item.experiment_id} className="xp-warning" role="alert"><Tag kind="warn">Test can’t reach every build</Tag> {item.keys.join(', ')} isn’t in version {item.versions_without_keys.join(', ')}.</p>)}
          {health.reports && (sources.length > 1 || reasons.length || versions.length > 1) ? <div className="xp-grid">
            {sources.length > 1 ? <section className="panel">
              <div className="panel-header"><h2>Launches by where config came from</h2></div>
              <table className="xp-table"><tbody>{sources.map(([source, count]) => <tr key={source}><td>{SOURCE_WORDS[source] ?? source}</td><td className="num"><Share part={count} whole={health.applied} unit="launches" /></td></tr>)}</tbody></table>
            </section> : null}
            {reasons.length ? <section className="panel">
              <div className="panel-header"><h2>Failed fetches</h2></div>
              <table className="xp-table"><tbody>{reasons.map(([reason, count]) => <tr key={reason}><td>{reason.replace(/_/g, ' ')}</td><td className="num"><Share part={count} whole={health.failed} unit="events" /></td></tr>)}</tbody></table>
            </section> : null}
            {versions.length > 1 ? <section className="panel">
              <div className="panel-header"><h2>By app version</h2></div>
              <table className="xp-table xp-stack"><thead><tr><th>Version</th><th className="num">Got config</th><th className="num">Failed</th></tr></thead>
                <tbody>{versions.map(([version, row]) => <tr key={version}><td data-label="Version">{version}</td><td className="num" data-label="Got config">{number(row.applied)}</td><td className="num" data-label="Failed">{number(row.failed)}</td></tr>)}</tbody></table>
            </section> : null}
          </div> : null}
        </>
      );
    }}</Region>
  );
}

/* ─── Who a test may take ─── */
function TestLimits({ game, settings }: { game: Game; settings: ConfigSettings }): ReactElement {
  const { lead } = useRoles();
  const { toast } = useNotify();
  const [ramp, setRamp] = useState(String(settings.ramp_percent));
  const [holdout, setHoldout] = useState(String(settings.holdout_percent));
  const [payers, setPayers] = useState(settings.protect_payers);
  const [paidDays, setPaidDays] = useState(String(settings.protect_new_paid_days));
  const [countries, setCountries] = useState(settings.protect_countries);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const save = async () => {
    const body = {
      ramp_percent: Number(ramp), holdout_percent: Number(holdout), protect_payers: payers, protect_new_paid_days: Number(paidDays),
      protect_countries: countries,
    };
    if (!(Number.isInteger(body.ramp_percent) && body.ramp_percent >= 1 && body.ramp_percent <= 100)) { setError('Day one takes 1 to 100% of a test’s players.'); return; }
    if (!(holdout.trim() && body.holdout_percent >= 0 && body.holdout_percent <= 20)) { setError('Hold out 0 to 20% of players.'); return; }
    if (!(paidDays.trim() && Number.isInteger(body.protect_new_paid_days) && body.protect_new_paid_days >= 0 && body.protect_new_paid_days <= 60)) { setError('Paid installs stay out for 0 to 60 days.'); return; }
    setBusy(true); setError('');
    try { await write(`${configPath(game)}/settings`, { method: 'PUT', body: JSON.stringify(body) }); toast('Test settings saved.'); }
    catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  return (
    <section className="panel settings-section">
      <div className="panel-header"><h2>Tests</h2></div>
      {lead ? (
        <form className="panel-body xp-form" noValidate onSubmit={(event) => { event.preventDefault(); void save(); }}>
          <div className="group-fields">
          <Field label="Share of a test’s players on day one (%)" htmlFor="test-ramp"><input id="test-ramp" type="number" min={1} max={100} value={ramp} onChange={(event) => setRamp(event.target.value)} /></Field>
          <Field label="Players kept out of every test (%)" htmlFor="test-holdout"><input id="test-holdout" type="number" min={0} max={20} value={holdout} onChange={(event) => setHoldout(event.target.value)} /></Field>
          <Field label="Keep new paid installs out for (days)" htmlFor="test-paid-days"><input id="test-paid-days" type="number" min={0} max={60} value={paidDays} onChange={(event) => setPaidDays(event.target.value)} /></Field>
          </div>
          <Field label="Countries kept out"><CountryPicker game={game} label="Countries kept out" value={countries} onChange={setCountries} /></Field>
          <div className="switch-row"><span>Keep paying players out of tests</span><Switch label="Keep paying players out" on={payers} onChange={setPayers} /></div>
          {error ? <FormError error={error} /> : null}
          <div><Button type="submit" variant="primary" loading={busy} loadingLabel="Saving…">Save test settings</Button></div>
        </form>
      ) : (
        <>
          <Facts rows={[
            ['Day one', `${settings.ramp_percent}% of a test’s players`],
            ['Kept out of every test', `${settings.holdout_percent}% of players`],
            ['Paying players', settings.protect_payers ? 'Kept out' : 'Can join'],
            ['New paid installs', settings.protect_new_paid_days ? `Kept out for ${settings.protect_new_paid_days} days` : 'Can join'],
            ['Countries kept out', settings.protect_countries.join(', ') || 'None'],
          ]} />
          <p className="help xp-foot">{LEAD_ONLY.replace('does this', 'changes this')}</p>
        </>
      )}
    </section>
  );
}

/* ─── Refresh and the kill switch ─── */
function Settings({ game, settings }: { game: Game; settings: ConfigSettings }): ReactElement {
  const { lead } = useRoles();
  const { me } = useSession();
  const { toast } = useNotify();
  const [refresh, setRefresh] = useState(String(Math.round(settings.refresh_seconds / 60)));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [killing, setKilling] = useState(false);
  const [killBusy, setKillBusy] = useState(false);
  const save = async () => {
    const body = { refresh_seconds: Math.round(Number(refresh) * 60) };
    if (!(body.refresh_seconds >= 60 && body.refresh_seconds <= 86_400)) { setError('Use 1 to 1440 minutes.'); return; }
    setBusy(true); setError('');
    try { await write(`${configPath(game)}/settings`, { method: 'PUT', body: JSON.stringify(body) }); toast('Settings saved.'); }
    catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  const kill = async () => {
    setKillBusy(true);
    try { await write(`${configPath(game)}/settings`, { method: 'PUT', body: JSON.stringify({ kill: true }) }); toast('Config paused for this game. It uses its built-in values.'); setKilling(false); }
    catch (caught) { toast(errorMessage(caught), null, 'error'); }
    finally { setKillBusy(false); }
  };
  return (
    <>
      <section className="panel settings-section">
        <div className="panel-header"><h2>Refresh</h2></div>
        {lead ? (
          <form className="panel-body xp-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
            <Field label="Games ask again every (minutes)" htmlFor="refresh-minutes"><input id="refresh-minutes" type="number" min={1} max={1440} value={refresh} onChange={(event) => setRefresh(event.target.value)} /></Field>
            {error ? <FormError error={error} /> : null}
            <div><Button type="submit" variant="primary" loading={busy} loadingLabel="Saving…">Save settings</Button></div>
          </form>
        ) : (
          <>
            <Facts rows={[['Games ask again', `every ${Math.round(settings.refresh_seconds / 60)} min`]]} />
            <p className="help xp-foot">{LEAD_ONLY.replace('does this', 'changes this')}</p>
          </>
        )}
      </section>
      {lead ? (
        <section className="panel settings-section settings-danger">
          <div className="panel-header"><h2>Danger zone</h2></div>
          <div className="panel-body">
            <div className="danger-row">
              <p>{settings.kill ? 'Config is paused: this game uses its built-in values.' : 'Stop sending config to this game. It falls back to its built-in values.'}</p>
              {settings.kill ? null : <button type="button" className="button danger" onClick={() => setKilling(true)}>Pause config for this game</button>}
            </div>
            {me.can_manage_team ? <p className="help xp-line">To switch Remote Config off completely, use <Link to="/experimental">Experimental</Link>.</p> : null}
          </div>
        </section>
      ) : null}
      <ConfirmDelete open={killing} onClose={() => { if (!killBusy) setKilling(false); }} onConfirm={() => void kill()} busy={killBusy} name={game.name} title={`Pause config for ${game.name}?`} confirmLabel="Pause config"
        consequences={['Every player of this game gets the values built into their build on the next fetch.', 'Nothing is deleted. Send config again from this page.']} />
    </>
  );
}

