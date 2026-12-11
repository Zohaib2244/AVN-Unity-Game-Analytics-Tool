import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ToastProvider } from '@avn/ui';
import { workspacePagesFor } from '@/app/workspacePages';
import type { ConnectRequest, ConnectState } from '@/lib/types';

const session = vi.hoisted(() => ({ value: { me: { can_manage_team: false, workspaces: [{ id: 'w1', name: 'Default' }] }, workspaceName: 'Default', refresh: async () => {} } as Record<string, unknown> }));
const state = vi.hoisted(() => ({ value: undefined as unknown, path: undefined as unknown, writes: [] as unknown[][], reads: [] as string[] }));
vi.mock('@/app/session', () => ({ useSession: () => session.value }));
vi.mock('@/api', () => ({
  useRead: (path: string | null) => { state.path = path; return { data: path ? state.value : undefined, isError: false, isFetching: false, fetchStatus: 'idle', refetch: () => {} }; },
  write: async (...args: unknown[]) => { state.writes.push(args); return {}; },
  request: async (path: string) => { state.reads.push(path); return { token: 'avnp_abcdSECRETSECRET' }; },
}));
vi.mock('./NotFound', () => ({ NotFoundPage: () => <p>Page not found</p> }));
import { RequestsPage } from './Requests';

afterEach(() => { cleanup(); state.value = undefined; state.path = undefined; state.writes = []; state.reads = []; });

const request = (changes: Partial<ConnectRequest>): ConnectRequest => ({
  id: 'r1', status: 'pending', kind: 'game', created_at: '2026-12-01T10:00:00Z', decided_at: null, decided_by: '', decided_via: '', name: 'Puzzle Panda', company_name: 'Panda Games',
  requester: { name: 'Dana Dev', email: '', machine: 'DANA-PC', from: '' }, versions: { app: '1.2.0', unity: '6000.0', plugin: '0.4.0', sdk: '2.1.0' },
  workspace_id: 'w1', workspace: 'Default', events: 12, icon_version: null,
  platforms: [{ platform: 'android', game_id: 'g1', bundle_id: 'com.panda.puzzle', name: 'Puzzle Panda', approval: 'pending', events: 12 }], ...changes,
});
const connect = (requests: ConnectRequest[]): ConnectState => ({ token: { active: true, prefix: 'avnp_ab12', created_at: '2026-12-01T09:00:00Z', created_by: 'boss', earlier: 0, has_text: true }, endpoint: 'https://ingest.example/v1/provision', push: { ntfy: true, actions: true, open_link: true }, requests });

describe('Requests', () => {
  it('is in the sidebar only for the people who manage the team', () => {
    expect(workspacePagesFor(false).map((page) => page.id)).not.toContain('requests');
    expect(workspacePagesFor(true).map((page) => page.id)).toContain('requests');
  });

  it('shows anyone else a not-found page and asks the server for nothing', () => {
    render(<ToastProvider><RequestsPage /></ToastProvider>);
    expect(screen.getByText('Page not found')).toBeInTheDocument();
    expect(state.path).toBeNull();
  });

  it('lists a pending request with its details and the three decisions', () => {
    session.value = { ...session.value, me: { can_manage_team: true, workspaces: [{ id: 'w1', name: 'Default' }] } };
    state.value = connect([request({}), request({ id: 'r2', status: 'denied', name: 'Old', decided_at: '2026-12-02T10:00:00Z', decided_by: 'boss@example.test', decided_via: 'ntfy' })]);
    render(<ToastProvider><RequestsPage /></ToastProvider>);
    const rows = screen.getAllByRole('row').slice(1);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent('Puzzle Panda');
    expect(rows[0]).toHaveTextContent('com.panda.puzzle');
    expect(rows[0]).toHaveTextContent('Dana Dev');
    expect(rows[0]).toHaveTextContent('Unity 6000.0');
    expect(rows[0]).toHaveTextContent('SDK 2.1.0');
    expect(rows[0]).toHaveTextContent('Pending');
    expect(rows[0]).toHaveTextContent('12 events received');
    expect(Array.from(rows[0]!.querySelectorAll('button')).map((button) => button.textContent)).toEqual(['Approve', 'Edit', 'Deny']);
    // A denied one can still be approved or edited, but not denied again.
    expect(Array.from(rows[1]!.querySelectorAll('button')).map((button) => button.textContent)).toEqual(['Approve', 'Edit']);
    expect(rows[1]).toHaveTextContent('phone');
  });

  it('marks a key request for an existing game and offers no edit', () => {
    session.value = { ...session.value, me: { can_manage_team: true, workspaces: [{ id: 'w1', name: 'Default' }] } };
    state.value = connect([request({}), request({ id: 'r3', kind: 'key', name: 'Old Game', events: 0 })]);
    render(<ToastProvider><RequestsPage /></ToastProvider>);
    const rows = screen.getAllByRole('row').slice(1);
    expect(rows[0]).toHaveTextContent('New game');
    expect(rows[1]).toHaveTextContent('Key for existing game');
    expect(rows[1]).toHaveTextContent('Plugin has no key yet');
    expect(rows[1]).not.toHaveTextContent('events received');
    expect(Array.from(rows[1]!.querySelectorAll('button')).map((button) => button.textContent)).toEqual(['Approve', 'Deny']);
  });

  it('says so when there are none', () => {
    session.value = { ...session.value, me: { can_manage_team: true, workspaces: [] } };
    state.value = connect([]);
    render(<ToastProvider><RequestsPage /></ToastProvider>);
    expect(screen.getByText('No requests yet')).toBeInTheDocument();
  });

  it('replaces the link secret from the token dialog, after asking', async () => {
    session.value = { ...session.value, me: { can_manage_team: true, workspaces: [] } };
    state.value = connect([]);
    render(<ToastProvider><RequestsPage /></ToastProvider>);
    fireEvent.click(screen.getByRole('button', { name: /Connect token/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'Replace link secret' }));
    expect(state.writes).toHaveLength(0); // nothing happens before the confirmation
    fireEvent.click(await screen.findByRole('button', { name: 'Replace secret' }));
    await waitFor(() => expect(state.writes).toHaveLength(1));
    expect(state.writes[0]![0]).toBe('/v1/connect/secret/rotate');
    expect(state.writes[0]![1]).toMatchObject({ method: 'POST' });
  });

  it('keeps the token hidden until Show, and reads it from the server only then', async () => {
    session.value = { ...session.value, me: { can_manage_team: true, workspaces: [] } };
    state.value = connect([]);
    render(<ToastProvider><RequestsPage /></ToastProvider>);
    fireEvent.click(screen.getByRole('button', { name: /Connect token/ }));
    expect(await screen.findByText(/avnp_ab12•+/)).toBeInTheDocument();
    expect(screen.getByText('https://ingest.example/v1/provision')).toBeInTheDocument();
    expect(state.reads).toHaveLength(0);
    fireEvent.click(screen.getByRole('button', { name: 'Show' }));
    expect(await screen.findByText('avnp_abcdSECRETSECRET')).toBeInTheDocument();
    expect(state.reads).toEqual(['/v1/connect/token']);
    fireEvent.click(screen.getByRole('button', { name: 'Hide' }));
    await waitFor(() => expect(screen.queryByText('avnp_abcdSECRETSECRET')).toBeNull());
  });

  it('says plainly when an older token has no text, and offers Replace', async () => {
    session.value = { ...session.value, me: { can_manage_team: true, workspaces: [] } };
    const base = connect([]);
    state.value = { ...base, token: { ...base.token, has_text: false } };
    render(<ToastProvider><RequestsPage /></ToastProvider>);
    fireEvent.click(screen.getByRole('button', { name: /Connect token/ }));
    expect(await screen.findByText(/can’t be copied/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Show' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Replace token' })).toBeInTheDocument();
  });
});
