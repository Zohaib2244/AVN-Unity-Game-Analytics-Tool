import { StrictMode, type ReactNode } from 'react';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { NotificationList, ToastProvider } from '@avn/ui';
import type { Game } from '@/lib/types';
import { HomePage } from './Home';

const game: Game = { id: 'g1', name: 'Hazelnut Valley', bundle_id: 'com.example.hazelnut', platform: 'android', created_at: '2026-01-01T00:00:00Z', events: 5 };
const { navigate } = vi.hoisted(() => ({ navigate: vi.fn() }));
vi.mock('@tanstack/react-router', () => ({
  Link: ({ children, className }: { children: ReactNode; className?: string }) => <a className={className}>{children}</a>,
  useNavigate: () => navigate,
}));
vi.mock('@/app/session', () => ({
  useSession: () => ({
    me: { is_admin: false, workspaces: [], email: 'owner@example.test', source: 'token' },
    overview: { games: [game], totals_ready: true, events: 5, dau_today: 0, storage_bytes: 0 },
    overviewError: null, retryOverview: () => undefined, workspace: 'w1', canManageGames: false, workspaceName: 'Work',
  }),
}));
vi.mock('@/app/live', () => ({ useLive: () => new Map(), freshest: () => undefined }));
vi.mock('@/app/browserPage', () => ({ lastBrowserPage: () => '/games/g1/levels?view=table' }));
vi.mock('./status/model', () => ({ useDatabaseHealth: () => ({ data: undefined, isError: false }), warningLines: () => [], gameName: () => '' }));

afterEach(() => { cleanup(); document.cookie = 'avn-resume-offered=; Path=/; Max-Age=0'; });

const home = () => render(<StrictMode><ToastProvider><HomePage /><NotificationList /></ToastProvider></StrictMode>);

it('offers Continue once per browser session, as one toast that the notification list never keeps', async () => {
  const user = userEvent.setup();
  const first = home();
  expect(await screen.findAllByText('Continue where you left off?')).toHaveLength(1);
  // It says where Continue goes.
  await waitFor(() => expect(screen.getByText('Levels · Hazelnut Valley')).toBeVisible());
  // The bell's list is the notification history: the offer is not in it.
  expect(document.querySelector('.toasts')).toContainElement(screen.getByText('Continue where you left off?'));
  expect(screen.getAllByText(/Continue where you left off/)).toHaveLength(1);
  await user.click(screen.getByRole('button', { name: 'Continue' }));
  expect(navigate).toHaveBeenCalledWith({ href: '/games/g1/levels?view=table' });
  expect(screen.queryByText('Continue where you left off?')).not.toBeInTheDocument();
  first.unmount();

  // Back on Games later in the same session: no second offer.
  home();
  await screen.findByText('Hazelnut Valley');
  expect(screen.queryByText('Continue where you left off?')).not.toBeInTheDocument();
});
