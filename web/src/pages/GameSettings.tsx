// Game settings (avn-ux pages.md "Settings"), in order of how often you need them: the game and how to connect it
// first, who can see it, then the settings you change rarely, each one line until opened (data collection, then
// housekeeping), and the Danger zone last. Archiving is reversible (at once, Undo in the toast); deleting asks for
// the bundle ID.
import { useRef, useState, type ReactElement, type ReactNode } from 'react';
import { Link, useNavigate } from '@tanstack/react-router';
import { ConfirmDelete } from '@avn/ui';
import { errorStatus, useRead, write } from '@/api';
import { useSession } from '@/app/session';
import { gamePath, gameURL } from '@/lib/games';
import { displayDate, fileSize, number, platformLabel } from '@/lib/format';
import type { AccessPerson, ApiKey, EnvironmentFix, EnvironmentFixes, EnvironmentSeen, Game, GameDetail } from '@/lib/types';
import { AccessPicker } from '@/components/AccessPicker';
import { Activity } from '@/components/Activity';
import { ConfirmDialog, DialogShell, Heading, LoadError, QueryRegion, Skeleton, useNotify, type ToastAction } from '@/components/feedback';
import { Field, FormError, useSubmit } from '@/components/forms';
import { CopyButton } from '@/components/CopyButton';
import { GameAvatar } from '@/components/GameAvatar';
import { Ico } from '@/components/icons';
import { removeIcon, uploadIcon } from './gameIcon';
import { Disclosure, useDisclosures, type Disclosures } from './player/Disclosure';
import { VersionDataPanel } from './VersionData';

const WRONG = ['development', 'test', 'debug'];

/* ─── Delete: permanent, so it asks for the bundle ID (feedback.md "Undo vs confirm") ─── */
export function DeleteGameDialog({ game, open, onClose, onConfirm, busy }: { game: Pick<GameDetail, 'name' | 'bundle_id' | 'events'>; open: boolean; onClose: () => void; onConfirm: () => void; busy?: boolean }): ReactElement {
  return (
    <ConfirmDelete open={open} onClose={onClose} onConfirm={onConfirm} name={game.bundle_id} title={`Delete ${game.name}?`} confirmLabel="Delete game" busy={busy}
      consequences={[
        'The game and its API key. Shipped builds using the key will stop sending data.',
        `The server keeps ${number(game.events)} events for manual recovery.`,
        'If you only want to pause collection, archive the game instead.',
      ]} />
  );
}

/* ─── The game's one API key: masked, Show and Copy; replacing it asks for the bundle ID ─── */
const maskKey = (key: string): string => `${key.slice(0, 12)}…${key.slice(-4)}`;

export function ApiKeyPanel({ game }: { game: Game }): ReactElement {
  const query = useRead<ApiKey>(`${gameURL(game)}/key`);
  const [shown, setShown] = useState(false);
  const key = query.data;
  return (
    <section className="panel settings-section">
      <div className="panel-header"><h2>API key</h2></div>
      <dl className="settings-facts">
        <div><dt title="Games send events with this key in the X-API-Key header.">Key</dt>
          <dd className="key-row">{key ? (
            <>
              <code>{shown ? key.api_key : maskKey(key.api_key)}</code>
              <button type="button" className="link-button small" aria-pressed={shown} onClick={() => setShown(!shown)}>{shown ? 'Hide' : 'Show'}</button>
              <CopyButton text={key.api_key} label="Copy key" done="Key copied." />
            </>
          ) : query.isError ? 'No working key' : '…'}</dd></div>
        {key ? <div><dt>Created</dt><dd>{displayDate(key.created_at)}</dd></div> : null}
      </dl>
    </section>
  );
}

export function ReplaceKeyDialog({ game, open, onClose, onConfirm, busy }: { game: Pick<Game, 'name' | 'bundle_id'>; open: boolean; onClose: () => void; onConfirm: () => void; busy?: boolean }): ReactElement {
  return (
    <ConfirmDelete open={open} onClose={onClose} onConfirm={onConfirm} name={game.bundle_id} busy={busy}
      title={`Replace the key of ${game.name}?`} confirmLabel="Replace key"
      consequences={['The current key. It stops working at once: builds already shipped with it stop sending events until they are updated with the new key.']} />
  );
}

/* ─── Edit name, bundle ID and notes ─── */
function EditGameDialog({ game, open, onClose, onSave }: { game: GameDetail; open: boolean; onClose: () => void; onSave: (values: Record<string, string>) => Promise<void> }): ReactElement {
  const { onSubmit, busy, error } = useSubmit(async (values) => { await onSave(values); onClose(); });
  return (
    <DialogShell open={open} onOpenChange={(next) => { if (!next && !busy) onClose(); }} title="Edit game">
      <form id="edit-form" onSubmit={onSubmit}>
        <p>Changes apply immediately. Existing events and keys are kept.</p>
        <Field label="Game name" htmlFor="edit-name"><input id="edit-name" name="name" defaultValue={game.name} required maxLength={128} /></Field>
        <Field label="Bundle ID" htmlFor="edit-bundle"><input id="edit-bundle" name="bundle_id" defaultValue={game.bundle_id} pattern="[A-Za-z0-9_\-]+(\.[A-Za-z0-9_\-]+)+" required maxLength={255} /></Field>
        <Field label="Platform" htmlFor="edit-platform" help="The platform is fixed so events never mix. Register the other platform as its own game."><input id="edit-platform" value={platformLabel(game.platform)} disabled readOnly /></Field>
        <Field label="Notes" htmlFor="edit-notes"><textarea id="edit-notes" name="notes" maxLength={2000} placeholder="Store links, release status, anything worth remembering" defaultValue={game.notes || ''} /></Field>
        {error ? <FormError error={error} /> : null}
        <div className="modal-actions"><button type="button" className="button" onClick={onClose} disabled={busy}>Cancel</button><button className="button primary" type="submit" disabled={busy} aria-busy={busy || undefined}>{busy ? 'Working…' : <>Save changes <Ico name="check" size={14} /></>}</button></div>
      </form>
    </DialogShell>
  );
}

/* ─── "Who can see this game": tick the members who may open it (admins and leads always can) ─── */
function AccessPanel({ game }: { game: Game }): ReactElement {
  const { toast, toastError } = useNotify();
  const path = `${gameURL(game)}/access`;
  const query = useRead<AccessPerson[]>(path);
  const [chosen, setChosen] = useState<string[] | null>(null);
  const [saving, setSaving] = useState(false);
  return (
    <section className="panel settings-section" id="access-panel">
      <div className="panel-header"><h2>Access</h2></div>
      <div className="panel-body" id="access-list">
        <QueryRegion query={query} path={path} skeleton={<Skeleton rows={1} columns={2} />} note={false}>{(people) => {
          const members = people.filter((person) => person.role === 'member' && !person.all_games);
          const everyone = people.filter((person) => person.role !== 'member' || person.all_games);
          const granted = members.filter((person) => person.has_access).map((person) => person.email);
          const save = async () => {
            setSaving(true);
            try { await write(path, { method: 'PUT', body: JSON.stringify({ emails: chosen }) }); setChosen(null); toast('Access updated.'); }
            catch (error) { toastError(error); }
            finally { setSaving(false); }
          };
          return (
            <>
              <div className="settings-access-row">
                <span>{members.length ? `${number(granted.length)} of ${number(members.length)} members have access` : 'No members yet. Add people on Team.'}</span>
                {members.length ? <button type="button" className="button" onClick={() => setChosen(granted)}>Choose members</button> : null}
              </div>
              {everyone.length ? <p className="small muted access-always">Always have access: {everyone.map((person) => person.name || person.email).join(', ')}</p> : null}
              {chosen !== null ? (
                <DialogShell open title="Who can see this game" onOpenChange={(next) => { if (!next && !saving) setChosen(null); }}>
                  <AccessPicker label="Members" searchLabel="Search members" options={members.map((person) => ({ value: person.email, label: person.name ? `${person.name} · ${person.email}` : person.email }))} chosen={chosen} onChange={setChosen} />
                  <div className="modal-actions">
                    <button type="button" className="button" disabled={saving} onClick={() => setChosen(null)}>Cancel</button>
                    <button type="button" className="button primary" id="save-access" disabled={saving} aria-busy={saving || undefined} onClick={() => void save()}>{saving ? 'Working…' : 'Save access'}</button>
                  </div>
                </DialogShell>
              ) : null}
            </>
          );
        }}</QueryRegion>
      </div>
    </section>
  );
}

/* ─── What each build reported as its environment, with "count it as production" fixes ─── */
function EnvironmentPanel({ game, manage }: { game: Game; manage: boolean }): ReactElement {
  const { toast, toastError } = useNotify();
  const path = `${gameURL(game)}/environment-fixes`;
  const query = useRead<EnvironmentFixes>(path);
  const [recount, setRecount] = useState<EnvironmentSeen | null>(null);
  const undoFix = async (id: string, message: string) => {
    try { await write(`${path}/${encodeURIComponent(id)}`, { method: 'DELETE' }); toast(message); }
    catch (error) { toastError(error); }
  };
  return (
    <section className="panel section-spacing" id="environment-panel">
      <div className="panel-header"><div><h2 title="Each build reports whether it is production, development or editor. A published build that was left in development mode is hidden by “Hide editor &amp; development data”. Re-count it here: the stored events are never changed, and you can undo it.">Environment</h2></div></div>
      <div className="panel-body" id="environment-list">
        <QueryRegion query={query} path={path} skeleton={<Skeleton rows={3} columns={3} />} note={false}>{(data) => {
          if (!data.seen.length) return <p className="help">No events yet. Builds appear here once they send data.</p>;
          const fixes = new Map(data.fixes.map((fix) => [fix.id, fix]));
          return (
            <>
              <div className="table-wrap"><table className="compact-table">
                <thead><tr><th>Reported as</th><th>Version</th><th>Build</th><th className="num">Players</th><th className="num">Events</th><th>Counted as</th>{manage ? <th><span className="sr-only">Actions</span></th> : null}</tr></thead>
                <tbody>{data.seen.map((row, index) => {
                  const fix = row.fix ? fixes.get(row.fix) : undefined;
                  const action = !manage ? null : fix ? <button type="button" className="button" onClick={() => void undoFix(fix.id, 'Back to as reported.')}>Undo</button> : WRONG.includes(row.environment) && row.app_version ? <button type="button" className="button" onClick={() => setRecount(row)}>Count as production…</button> : null;
                  return (
                    <tr key={index}>
                      <td><span className={`pill ${WRONG.includes(row.environment) || row.environment === 'editor' ? '' : 'good'}`}>{row.environment}</span></td>
                      <td>{row.app_version || '—'}</td><td>{row.build || '—'}</td>
                      <td className="num">{number(row.players)}</td><td className="num">{number(row.events)}</td>
                      <td>{fix ? <><span className="pill good">{fix.to_environment}</span> <span className="small muted">corrected</span></> : <span className="small muted">as reported</span>}</td>
                      {manage ? <td className="num">{action}</td> : null}
                    </tr>
                  );
                })}</tbody>
              </table></div>
              {data.fixes.length ? null : <p className="help">Nothing is corrected. If real players show up as development, use “Count as production” on their build.</p>}
            </>
          );
        }}</QueryRegion>
      </div>
      <ConfirmDialog open={!!recount} onClose={() => setRecount(null)} title={`Count version ${recount?.app_version} as production?`} label="Count as production"
        message={recount ? `${number(recount.players)} ${recount.players === 1 ? 'player' : 'players'} and ${number(recount.events)} events from this build${recount.build ? ` (build ${recount.build})` : ''} reported ${recount.environment}. They will be counted as production everywhere in the dashboard (overview, players, funnels, levels, filters and export filters), including events that arrive later from this build. Only do this if the build is really published. The stored events are not changed and you can undo it from this table.` : ''}
        onConfirm={async () => {
          const row = recount!;
          const fix = await write<Partial<EnvironmentFix> | null>(path, { method: 'POST', body: JSON.stringify({ from_environment: row.environment, to_environment: 'production', app_version: row.app_version, build: row.build || null }) });
          const undo: ToastAction | null = fix?.id ? { label: 'Undo', run: () => void undoFix(fix.id!, 'Back to as reported.') } : null;
          toast(`Version ${row.app_version} now counts as production.`, undo);
        }} />
    </section>
  );
}

/* ─── The page ─── */
/** A settings section that stays one line (its name and what it is set to) until opened; its contents load when opened. */
function Fold({ name, title, summary, disclosures, children }: { name: string; title: string; summary?: string; disclosures: Disclosures; children: ReactNode }): ReactElement {
  const open = disclosures.isOpen(name, false);
  return (
    <Disclosure name={name} disclosures={disclosures} className="settings-fold" summaryClassName="settings-fold-head" summary={<><strong>{title}</strong>{summary ? <span className="muted">{summary}</span> : null}</>}>
      <div className="settings-fold-body">{open ? children : null}</div>
    </Disclosure>
  );
}

export function GameSettingsPage({ game }: { game: Game }): ReactElement {
  const { me, overview, workspace, workspaceName, canManageGames: manage, variantsOf, refresh, chooseWorkspace } = useSession();
  const navigate = useNavigate();
  const { toast, toastError } = useNotify();
  const path = gameURL(game);
  const query = useRead<GameDetail>(path);
  const iconInput = useRef<HTMLInputElement>(null);
  const [editing, setEditing] = useState(false);
  const [moving, setMoving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [replacingKey, setReplacingKey] = useState(false);
  const [keyBusy, setKeyBusy] = useState(false);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [target, setTarget] = useState(() => me.workspaces.find((item) => item.id !== workspace)?.id || '');
  const variants = variantsOf(game);
  const folds = useDisclosures(`avn-settings-folds-${game.id}`);

  const update = async (changes: Record<string, unknown>, message: string, undo: ToastAction | null = null) => {
    await write(path, { method: 'PATCH', body: JSON.stringify(changes) });
    await refresh();
    toast(message, undo);
  };
  const archive = async () => {
    try { await update({ archived: true }, 'Game archived. Collection is paused.', { label: 'Undo', run: () => update({ archived: false }, 'Game restored. Collection has resumed.').catch(toastError) }); }
    catch (error) { toastError(error); }
  };
  const restore = async () => { try { await update({ archived: false }, 'Game restored. Collection has resumed.'); } catch (error) { toastError(error); } };
  const changeIcon = async () => {
    const file = iconInput.current?.files?.[0]; if (!file) return;
    try { await uploadIcon(variants.length ? variants : [game], file); await refresh(); toast('Icon updated.'); }
    catch (error) { toastError(error); }
    finally { if (iconInput.current) iconInput.current.value = ''; }
  };
  const dropIcon = async () => {
    try { await removeIcon(variants); await refresh(); toast('Icon removed.'); }
    catch (error) { toastError(error); }
  };
  const remove = async () => {
    setDeleteBusy(true);
    try {
      await write(`${path}?${new URLSearchParams({ confirm: game.bundle_id })}`, { method: 'DELETE' });
      setDeleting(false);
      await navigate({ to: '/' });
      await refresh();
    } catch (error) { toastError(error); }
    finally { setDeleteBusy(false); }
  };
  const targetName = me.workspaces.find((item) => item.id === target)?.name || '';

  if (query.isError && query.data === undefined) {
    return <>{errorStatus(query.error) === 404 ? <Heading title="Game not found" subtitle="This game is not in your workspace." /> : <Heading title="Game settings" subtitle="The settings couldn’t load." />}<LoadError error={query.error} onRetry={() => query.refetch()} /><Link className="button" to="/">Back to games</Link></>;
  }
  return (
    <QueryRegion query={query} path={path} skeleton={<Skeleton kind="stats" />}>{(detail) => {
      const archived = Boolean(detail.archived_at);
      const thresholds = detail.analytics_thresholds;
      return (
        <>
          <Heading title="Game settings" actions={<Link className="button" to={gamePath(game, 'exports')}><Ico name="export" size={15} /> Export data</Link>} />
          <section className="panel settings-section">
            <div className="panel-header"><h2>Game</h2>{manage ? <button type="button" className="button" onClick={() => setEditing(true)}><Ico name="settings" size={15} /> Edit game</button> : null}</div>
            <div className="settings-identity">
              <GameAvatar name={detail.name} games={variants} className="icon-large" />
              <strong>{detail.name}</strong>
              {manage ? (
                <div className="icon-actions">
                  <button className="button" type="button" onClick={() => iconInput.current?.click()}><Ico name="upload" size={13} /> {detail.icon_updated_at ? 'Change icon' : 'Upload icon'}</button>
                  <input ref={iconInput} id="icon-file" type="file" accept="image/*" hidden onChange={() => void changeIcon()} />
                  {variants.some((item) => item.icon_updated_at) ? <button type="button" className="button" id="icon-remove" onClick={() => void dropIcon()}>Remove icon</button> : null}
                </div>
              ) : null}
            </div>
            <dl className="settings-facts">
              <div><dt>Bundle ID</dt><dd><code>{detail.bundle_id}</code></dd></div>
              <div><dt>Platform</dt><dd>{platformLabel(detail.platform)}</dd></div>
              <div><dt>Status</dt><dd>{archived ? <span className="pill bad" title={`Archived ${displayDate(detail.archived_at)}. New events queue on devices until restored.`}>Archived · collection paused</span> : <span className="pill good">{detail.last_event ? 'Active' : 'Ready for events'}</span>}</dd></div>
              <div><dt>Registered</dt><dd>{displayDate(detail.created_at)}</dd></div>
              <div className="settings-notes"><dt>Notes</dt><dd>{detail.notes || '—'}</dd></div>
            </dl>
          </section>
          <section className="panel settings-section">
            <div className="panel-header"><h2>Connect</h2></div>
            <dl className="settings-facts">
              <div><dt title="Send batches with an API key in the X-API-Key header.">Endpoint</dt><dd className="copy-row"><code>POST {overview.ingest_url}</code><CopyButton text={overview.ingest_url} label="Copy endpoint" done="Endpoint copied." /></dd></div>
              {detail.sdk_version || detail.plugin_version ? <div><dt title={detail.sdk_seen_at ? `Last reported ${displayDate(detail.sdk_seen_at)}` : undefined}>SDK</dt><dd>{[detail.sdk_version, detail.plugin_version ? `plugin ${detail.plugin_version}` : ''].filter(Boolean).join(' · ')}</dd></div> : null}
              <div><dt>Game ID</dt><dd className="copy-row"><code>{detail.id}</code><CopyButton text={detail.id} label="Copy game ID" done="Game ID copied." /></dd></div>
            </dl>
            {/^https:\/\/(?!localhost|127\.)/.test(overview.ingest_url) ? null : <p className="help settings-note">Set <code>AVN_PUBLIC_INGEST_URL</code> to show the public endpoint.</p>}
          </section>
          <ApiKeyPanel game={game} />
          {manage ? <AccessPanel game={game} /> : null}
          <section className="panel settings-section">
            <div className="panel-header"><h2>Data collection</h2></div>
            <dl className="settings-facts">
              <div><dt>Events collected</dt><dd>{number(detail.events)} · {detail.event_names == null ? 'event catalog catching up' : `${number(detail.event_names)} names`}</dd></div>
              <div><dt>Events today (UTC)</dt><dd>{number(detail.today)}</dd></div>
              <div><dt>First event</dt><dd>{displayDate(detail.first_event)}</dd></div>
              <div><dt>Latest event</dt><dd>{displayDate(detail.last_event)}</dd></div>
              <div><dt>Storage</dt><dd>{fileSize(detail.storage_bytes)}</dd></div>
              <div><dt>Event definitions</dt><dd className="settings-value"><span>{number(detail.definitions)}</span><Link className="button" to={gamePath(game, 'dictionary')}><Ico name="book" size={15} /> Event dictionary</Link></dd></div>
            </dl>
            <Fold name="activity" title="Event activity" disclosures={folds}><div id="activity"><Activity game={game} /></div></Fold>
            <Fold name="confidence" title="Analysis confidence" disclosures={folds} summary={`Levels need ${number(thresholds.levels_min_players)} players${thresholds.levels_override != null ? ' · customised' : ' · workspace defaults'}`}><ThresholdsPanel game={game} thresholds={thresholds} manage={manage} /></Fold>
            <Fold name="environment" title="Environment" disclosures={folds} summary="Re-count misreported builds"><EnvironmentPanel game={game} manage={manage} /></Fold>
          </section>
          {manage ? (
            <section className="panel settings-section">
              <div className="panel-header"><h2>Housekeeping</h2></div>
              {me.is_admin && me.workspaces.length > 1 ? (
                <Fold name="workspace" title="Workspace" disclosures={folds} summary={`In ${workspaceName}${variants.length > 1 ? ' · moves with its other platform' : ''}`}>
                  <p className="help">Members’ per-game access is cleared when the game moves.</p>
                  <div className="icon-actions">
                    <select id="move-target" aria-label="Move to workspace" value={target} onChange={(event) => setTarget(event.target.value)}>{me.workspaces.filter((item) => item.id !== workspace).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select>
                    <button className="button" type="button" id="move-game" onClick={() => setMoving(true)}>Move game…</button>
                  </div>
                </Fold>
              ) : null}
              <Fold name="versions" title="Data by version" disclosures={folds} summary="Delete events from old builds"><VersionDataPanel game={game} bundleId={detail.bundle_id} /></Fold>
            </section>
          ) : null}
          {manage ? (
            <section className="panel settings-section settings-danger">
              <div className="panel-header"><h2>Danger zone</h2></div>
              <div className="panel-body">
                <div className="danger-row"><p>{archived ? 'Resume collection and accept queued events.' : 'Pause collection. You can restore the game at any time.'}</p><button type="button" className="button" onClick={() => void (archived ? restore() : archive())}>{archived ? 'Restore game' : 'Archive game'}</button></div>
                <div className="danger-row"><p>Make a new key. Builds with the old one stop sending.</p><button type="button" className="button danger" onClick={() => setReplacingKey(true)}>Replace key</button></div>
                <div className="danger-row"><p>Remove the game and its keys. The server keeps its events.</p><button type="button" className="button danger" onClick={() => setDeleting(true)}>Delete game</button></div>
              </div>
            </section>
          ) : null}
          <EditGameDialog game={detail} open={editing} onClose={() => setEditing(false)} onSave={(values) => update(values, 'Game updated.')} />
          <ConfirmDialog open={moving} onClose={() => setMoving(false)} title={`Move ${detail.name} to ${targetName}?`} label="Move game"
            message={`${variants.length > 1 ? 'Both platform versions move. ' : ''}Events, keys and the dictionary go with it, and collection keeps working. Members of ${workspaceName} lose their access to it, and you can grant it again in ${targetName}.`}
            onConfirm={async () => {
              await write(`${path}/move`, { method: 'POST', body: JSON.stringify({ workspace_id: target }) });
              chooseWorkspace(target); toast('Game moved.');
              await refresh();
              await navigate({ to: gamePath(game, 'settings') });
            }} />
          <ReplaceKeyDialog game={detail} open={replacingKey} busy={keyBusy} onClose={() => { if (!keyBusy) setReplacingKey(false); }}
            onConfirm={() => void (async () => {
              setKeyBusy(true);
              try { await write(`${path}/key/replace`, { method: 'POST' }); setReplacingKey(false); toast('Key replaced. Builds with the old key have stopped sending events.'); } catch (error) { toastError(error); } finally { setKeyBusy(false); }
            })()} />
          <DeleteGameDialog game={detail} open={deleting} onClose={() => { if (!deleteBusy) setDeleting(false); }} onConfirm={() => void remove()} busy={deleteBusy} />
        </>
      );
    }}</QueryRegion>
  );
}

/* ─── Analysis confidence: per-game overrides of the workspace thresholds ─── */
function ThresholdsPanel({ game, thresholds, manage }: { game: Game; thresholds: GameDetail['analytics_thresholds']; manage: boolean }): ReactElement {
  const { refresh } = useSession();
  const { toast } = useNotify();
  const { onSubmit, busy, error } = useSubmit(async (values) => {
    const payload = Object.fromEntries(Object.entries({ ...values, retention_min_users: thresholds.retention_override == null ? '' : String(thresholds.retention_override) }).map(([key, value]) => [key, value === '' ? null : Number(value)]));
    await write(`${gameURL(game)}/analytics-thresholds`, { method: 'PATCH', body: JSON.stringify(payload) });
    await refresh();
    toast('Game confidence thresholds saved.');
  });
  return (
    <section className="panel section-spacing">
      <div className="panel-header"><div><h2 title="Small samples stay visible with a warning. Leave a field blank to inherit the workspace default.">Analysis confidence</h2></div></div>
      <form className="panel-body" id="game-threshold-form" onSubmit={onSubmit}>
        <div className="threshold-grid">
          <Field label="Level minimum players" htmlFor="game-levels-min" help={`Effective: ${number(thresholds.levels_min_players)}`}><input id="game-levels-min" name="levels_min_players" type="number" min={1} max={1000000} defaultValue={thresholds.levels_override ?? ''} placeholder={String(thresholds.levels_min_players)} disabled={!manage} /></Field>
        </div>
        {error ? <FormError error={error} /> : null}
        {manage ? <button className="button primary" type="submit" disabled={busy} aria-busy={busy || undefined}>{busy ? 'Working…' : 'Save game overrides'}</button> : <p className="help">Only an admin or team lead can change these values.</p>}
      </form>
    </section>
  );
}
