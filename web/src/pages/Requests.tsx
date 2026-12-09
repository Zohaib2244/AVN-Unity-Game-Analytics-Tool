// Requests (admin): games the Unity editor plugin asked for. New games already collect events with
// their keys; the owner approves, edits or denies them here (or from the push on their phone). The
// connect token that lets the plugin ask is made and replaced from the toolbar.
import { useEffect, useRef, useState, type ReactElement } from 'react';
import { Link } from '@tanstack/react-router';
import { useRead, write } from '@/api';
import { useSession } from '@/app/session';
import { CopyButton } from '@/components/CopyButton';
import { ConfirmDialog, DialogShell, Empty, Heading, QueryRegion, Skeleton, useNotify } from '@/components/feedback';
import { Field, FormError, useSubmit } from '@/components/forms';
import { Ico } from '@/components/icons';
import { gamePath, iconFromFile, initials } from '@/lib/games';
import { displayDate, number, platformLabel } from '@/lib/format';
import type { ConnectRequest, ConnectState } from '@/lib/types';
import { NotFoundPage } from './NotFound';

const PATH = '/v1/connect';
const STATUS: Record<ConnectRequest['status'], [string, string]> = { pending: ['Pending', 'warn'], approved: ['Approved', ''], denied: ['Denied', 'bad'] };

const KIND: Record<ConnectRequest['kind'], string> = { game: 'New game', key: 'Key for existing game' };

const decided = (request: ConnectRequest): string => {
  if (request.kind === 'key' && (request.status === 'pending' || !request.decided_at)) return 'Plugin has no key yet';
  if (request.status === 'pending' || !request.decided_at) return `${number(request.events)} ${request.events === 1 ? 'event' : 'events'} received`;
  const who = request.decided_via === 'ntfy' ? 'phone' : request.decided_by.split('@')[0];
  return `${displayDate(request.decided_at)} · ${who}`;
};

function RequestIcon({ request }: { request: ConnectRequest }): ReactElement {
  return (
    <span className={`game-avatar ${request.icon_version ? 'has-icon' : ''}`}>
      {request.icon_version ? <img src={`${PATH}/requests/${request.id}/icon?v=${encodeURIComponent(request.icon_version)}`} alt="" loading="lazy" width={42} height={42} /> : initials(request.name)}
    </span>
  );
}

/* ─── Edit: name, bundle IDs, workspace and icon of a game that isn't approved yet ─── */
function EditDialog({ request, onClose, onSaved }: { request: ConnectRequest | null; onClose: () => void; onSaved: () => Promise<void> }): ReactElement {
  const { me } = useSession();
  const [file, setFile] = useState<File | null>(null);
  const { onSubmit, busy, error } = useSubmit(async (values) => {
    if (!request) return;
    const changes: Record<string, string> = {};
    if (values.name && values.name !== request.name) changes.name = values.name;
    for (const item of request.platforms) {
      const key = `${item.platform}_bundle_id`;
      if (values[key] && values[key] !== item.bundle_id) changes[key] = values[key];
    }
    if (values.workspace_id && values.workspace_id !== request.workspace_id) changes.workspace_id = values.workspace_id;
    if (Object.keys(changes).length) await write(`${PATH}/requests/${request.id}`, { method: 'PATCH', body: JSON.stringify(changes) });
    if (file) await write(`${PATH}/requests/${request.id}/icon`, { method: 'PUT', body: await iconFromFile(file), headers: { 'Content-Type': 'image/png' } });
    await onSaved();
    onClose();
  });
  useEffect(() => { setFile(null); }, [request?.id]);
  return (
    <DialogShell open={!!request} onOpenChange={(next) => { if (!next && !busy) onClose(); }} title={request ? `Edit ${request.name}` : 'Edit'}>
      {request ? (
        <form id="request-edit" onSubmit={onSubmit}>
          <Field label="Game name" htmlFor="request-name"><input id="request-name" name="name" defaultValue={request.name} required maxLength={128} /></Field>
          {request.platforms.map((item) => (
            <Field key={item.platform} label={`${platformLabel(item.platform)} bundle ID`} htmlFor={`request-${item.platform}`}>
              <input id={`request-${item.platform}`} name={`${item.platform}_bundle_id`} defaultValue={item.bundle_id} required maxLength={255}
                pattern={item.platform === 'android' ? '[A-Za-z][A-Za-z0-9_]*(\\.[A-Za-z][A-Za-z0-9_]*)+' : '[A-Za-z0-9][A-Za-z0-9\\-]*(\\.[A-Za-z0-9][A-Za-z0-9\\-]*)+'} />
            </Field>
          ))}
          <Field label="Workspace" htmlFor="request-workspace">
            <select id="request-workspace" name="workspace_id" defaultValue={request.workspace_id ?? ''}>{me.workspaces.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select>
          </Field>
          <Field label="Icon" htmlFor="request-icon"><input id="request-icon" type="file" accept="image/*" onChange={(event) => setFile(event.target.files?.[0] ?? null)} /></Field>
          {error ? <FormError error={error} /> : null}
          <div className="modal-actions"><button type="button" className="button" onClick={onClose} disabled={busy}>Cancel</button><button className="button primary" type="submit" disabled={busy} aria-busy={busy || undefined}>{busy ? 'Working…' : <>Save changes <Ico name="check" size={14} /></>}</button></div>
        </form>
      ) : null}
    </DialogShell>
  );
}

/* ─── The connect token: made, replaced and revoked here; its text is shown once ─── */
type Confirm = 'replace' | 'revoke' | 'secret' | null;

function TokenDialog({ open, onClose, state, onChanged }: { open: boolean; onClose: () => void; state: ConnectState; onChanged: () => Promise<void> }): ReactElement {
  const { toast, toastError } = useNotify();
  const [shown, setShown] = useState('');
  const [confirm, setConfirm] = useState<Confirm>(null);
  const [busy, setBusy] = useState(false);
  const token = state.token;
  useEffect(() => { if (!open) { setShown(''); setConfirm(null); } }, [open]);
  const make = async () => {
    setBusy(true);
    try { const made = await write<{ token: string }>(`${PATH}/token`, { method: 'POST' }); setShown(made.token); await onChanged(); }
    catch (error) { toastError(error); }
    finally { setBusy(false); }
  };
  return (
    <>
      <DialogShell open={open && !confirm} onOpenChange={(next) => { if (!next) onClose(); }} title="Connect token">
        <dl className="settings-facts token-facts">
          <div><dt>Status</dt><dd>{token.active ? <span className="pill good">Active</span> : <span className="pill">None</span>}{token.active ? <span className="muted small"> <code>{token.prefix}…</code> · {displayDate(token.created_at)}</span> : null}</dd></div>
          <div><dt>Endpoint</dt><dd className="copy-row">{state.endpoint ? <><code>POST {state.endpoint}</code><CopyButton text={state.endpoint} label="Copy endpoint" done="Endpoint copied." /></> : <span className="muted">Set AVN_PUBLIC_INGEST_URL</span>}</dd></div>
          <div><dt>Phone alerts</dt><dd className="copy-row"><span>{state.push.ntfy ? (state.push.actions ? 'On, with Approve and Deny' : 'On, without buttons') : 'Off'}</span><button type="button" className="button table-action" onClick={() => setConfirm('secret')} disabled={busy}>Replace link secret</button></dd></div>
        </dl>
        {shown ? (
          <>
            <code className="key-display">{shown}</code>
            <p className="small">Copy it now. It isn’t shown again.</p>
          </>
        ) : null}
        <div className="modal-actions">
          {shown ? <CopyButton text={shown} label="Copy token" done="Token copied." /> : null}
                    {token.active ? <button type="button" className="button danger" onClick={() => setConfirm('revoke')} disabled={busy}>Revoke</button> : null}
          <button type="button" className={`button ${token.active ? '' : 'primary'}`} disabled={busy} aria-busy={busy || undefined} onClick={() => (token.active ? setConfirm('replace') : void make())}>{token.active ? 'Replace token' : 'Make token'}</button>
          <button type="button" className="button" onClick={onClose}>Done</button>
        </div>
      </DialogShell>
      <ConfirmDialog open={confirm === 'replace'} onClose={() => setConfirm(null)} title="Replace the token?" message="The old one stops working at once. Plugins need the new one." label="Replace token" danger onConfirm={make} />
      <ConfirmDialog open={confirm === 'secret'} onClose={() => setConfirm(null)} title="Replace the link secret?" message="Every Approve and Deny link already sent to your phone stops working. New requests get working links." label="Replace secret" danger
        onConfirm={async () => { await write(`${PATH}/secret/rotate`, { method: 'POST' }); toast('Old Approve and Deny links no longer work.'); }} />
      <ConfirmDialog open={confirm === 'revoke'} onClose={() => setConfirm(null)} title="Revoke the token?" message="Plugins can’t connect until you make a new one. Games already connected keep working." label="Revoke token" danger
        onConfirm={async () => { await write(`${PATH}/token`, { method: 'DELETE' }); toast('Token revoked.'); await onChanged(); }} />
    </>
  );
}

export function RequestsPage(): ReactElement {
  const session = useSession();
  const { me, workspaceName } = session;
  const { toast, toastError } = useNotify();
  const query = useRead<ConnectState>(me.can_manage_team ? PATH : null, { refetchInterval: 30000, background: true });
  const [editing, setEditing] = useState<ConnectRequest | null>(null);
  const [denying, setDenying] = useState<ConnectRequest | null>(null);
  const [tokenOpen, setTokenOpen] = useState(false);
  const [busy, setBusy] = useState('');
  const marked = new URLSearchParams(location.search).get('request');
  const row = useRef<HTMLTableRowElement | null>(null);
  useEffect(() => { row.current?.scrollIntoView({ block: 'center' }); }, [query.data === undefined, marked]);
  if (!me.can_manage_team) return <NotFoundPage />;
  const reload = async (message?: string) => { await session.refresh(); if (message) toast(message); };

  const approve = async (request: ConnectRequest) => {
    setBusy(request.id);
    try {
      const done = await write<ConnectRequest>(`${PATH}/requests/${request.id}/approve`, { method: 'POST', body: JSON.stringify({}) });
      await reload(request.kind === 'key' ? `Approved. The plugin gets a key for ${done.name} the next time it connects.` : `Approved. ${done.name} is in ${done.workspace ?? workspaceName}.`);
    } catch (error) { toastError(error); }
    finally { setBusy(''); }
  };

  return (
    <>
      <Heading title="Requests" actions={<button type="button" className="button" onClick={() => setTokenOpen(true)}><Ico name="key" size={15} /> Connect token</button>} />
      <QueryRegion query={query} path={PATH} skeleton={<Skeleton rows={4} columns={6} />}>{(state) => (
        <>
          {state.requests.length ? (
            <section className="panel">
              <div className="table-wrap requests-table"><table>
                <thead><tr><th>Game</th><th>Stores</th><th>From</th><th>Versions</th><th>Status</th><th><span className="sr-only">Actions</span></th></tr></thead>
                <tbody>{state.requests.map((request) => {
                  const [label, tone] = STATUS[request.status];
                  const first = request.platforms[0];
                  return (
                    <tr key={request.id} data-request={request.id} ref={request.id === marked ? row : undefined} aria-current={request.id === marked || undefined} className={request.id === marked ? 'is-marked' : undefined}>
                      <td data-label="Game"><div className="request-game"><RequestIcon request={request} /><div><strong>{request.name}</strong><p className="small muted">{KIND[request.kind]} · {request.company_name || request.workspace || '—'}</p></div></div></td>
                      <td data-label="Stores">{request.platforms.map((item) => <p key={item.platform} className="small"><span className="muted">{platformLabel(item.platform)}</span> <code>{item.bundle_id}</code></p>)}</td>
                      <td data-label="From">{request.requester.name}<p className="small muted">{request.requester.machine || '—'}</p><p className="small muted request-when">{displayDate(request.created_at)}</p></td>
                      <td data-label="Versions" className="small">{[request.versions.app, request.versions.unity && `Unity ${request.versions.unity}`].filter(Boolean).join(' · ') || '—'}<p className="muted">{[request.versions.plugin && `Plugin ${request.versions.plugin}`, request.versions.sdk && `SDK ${request.versions.sdk}`].filter(Boolean).join(' · ') || '—'}</p></td>
                      <td data-label="Status">{tone ? <span className={`pill ${tone}`}>{label}</span> : <span>{label}</span>}<p className="small muted">{decided(request)}</p></td>
                      <td className="request-actions">
                        {request.status === 'approved' ? (first ? <Link className="button table-action" to={gamePath({ id: first.game_id })}>Open</Link> : null) : (
                          <>
                            <button type="button" className="button table-action" disabled={busy === request.id} aria-busy={busy === request.id || undefined} onClick={() => void approve(request)}>Approve</button>
                            {request.kind === 'game' ? <button type="button" className="button table-action" onClick={() => setEditing(request)}>Edit</button> : null}
                            {request.status === 'pending' ? <button type="button" className="button danger table-action" onClick={() => setDenying(request)}>Deny</button> : null}
                          </>
                        )}
                      </td>
                    </tr>
                  );
                })}</tbody>
              </table></div>
            </section>
          ) : <Empty title="No requests yet" />}
          <TokenDialog open={tokenOpen} onClose={() => setTokenOpen(false)} state={state} onChanged={() => reload()} />
        </>
      )}</QueryRegion>
      <EditDialog request={editing} onClose={() => setEditing(null)} onSaved={async () => { await reload('Saved.'); }} />
      <ConfirmDialog open={!!denying} onClose={() => setDenying(null)} title={`Deny ${denying?.name ?? ''}?`} message={denying?.kind === 'key' ? 'The plugin is told no. The game and its keys stay as they are.' : 'Its keys stop working and the game is hidden. Events already received are kept.'} label="Deny request" danger
        onConfirm={async () => { await write(`${PATH}/requests/${denying!.id}/deny`, { method: 'POST' }); await reload('Denied.'); }} />
    </>
  );
}

