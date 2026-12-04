import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api';
import { RemoteConfigGate, RemoteConfigOff, isRemoteConfigOff } from './parts';

const session = vi.hoisted(() => ({ admin: false, refresh: vi.fn() }));
vi.mock('@tanstack/react-router', () => ({ Link: ({ to, children, className }: { to: string; children: unknown; className?: string }) => <a href={to} className={className}>{children as never}</a> }));
vi.mock('@/app/session', () => ({ useSession: () => ({ me: { can_manage_team: session.admin }, refresh: session.refresh }) }));

describe('Remote Config off state', () => {
  it('recognises the server’s 404 and nothing else', () => {
    expect(isRemoteConfigOff(new ApiError('Remote Config is turned off for this game', 404))).toBe(true);
    expect(isRemoteConfigOff(new ApiError('Game not found', 404))).toBe(false);
    expect(isRemoteConfigOff(new ApiError('Remote Config is turned off for this game', 500))).toBe(false);
    expect(isRemoteConfigOff(new Error('boom'))).toBe(false);
  });
  it('says what it means and who can change it, with a way to look again', () => {
    render(<RemoteConfigOff onRetry={() => undefined} />);
    expect(screen.getByRole('heading', { name: /isn’t on for this game/ })).toBeTruthy();
    expect(screen.getByText('Ask an admin to turn on Remote Config for this game.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Check again' })).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Open Experimental' })).toBeNull();
  });
  it('gives an admin the link to the switch instead of telling them to ask one', () => {
    render(<RemoteConfigOff admin onRetry={() => undefined} />);
    expect(screen.getByRole('link', { name: 'Open Experimental' })).toHaveAttribute('href', '/experimental');
    expect(screen.queryByText(/Ask an admin/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull();
  });
});

describe('RemoteConfigGate', () => {
  const game = (on: boolean) => ({ id: 'g', name: 'G', features: { remote_config: on } }) as never;
  it('shows the calm off state without rendering the page (so it makes no reads that would 404)', () => {
    session.admin = true;
    render(<RemoteConfigGate game={game(false)} title="Config"><p>The page</p></RemoteConfigGate>);
    expect(screen.getByRole('heading', { name: 'Config' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open Experimental' })).toBeTruthy();
    expect(screen.queryByText('The page')).toBeNull();
  });
  it('renders the page when the feature is on, and the member line for a member', () => {
    session.admin = false;
    const view = render(<RemoteConfigGate game={game(true)} title="Config"><p>The page</p></RemoteConfigGate>);
    expect(screen.getByText('The page')).toBeTruthy();
    view.rerender(<RemoteConfigGate game={game(false)} title="Config"><p>The page</p></RemoteConfigGate>);
    expect(screen.getByText('Ask an admin to turn on Remote Config for this game.')).toBeTruthy();
  });
});
