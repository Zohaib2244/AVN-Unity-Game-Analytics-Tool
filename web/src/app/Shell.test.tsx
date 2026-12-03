import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ToastProvider } from '@avn/ui';
import { afterEach, expect, it, vi } from 'vitest';
import { Shell } from './Shell';

const { copyText } = vi.hoisted(() => ({ copyText: vi.fn() }));
vi.mock('@/lib/store', async (original) => ({ ...await original<typeof import('@/lib/store')>(), copyText }));
vi.mock('@tanstack/react-router', () => ({
  Link: 'a',
  useNavigate: () => vi.fn(),
  useRouterState: ({ select }: { select: (state: unknown) => unknown }) => select({ location: { pathname: '/', href: '/', search: {} } }),
}));
vi.mock('./session', () => ({
  useSession: () => ({ me: { source: 'local', workspaces: [] }, overview: { games: [] }, role: 'admin' }),
}));
vi.mock('./GameSection', () => ({ useCurrentGame: () => ({ game: null, section: 'overview' }) }));
vi.mock('./nutbot', () => ({ useNutBot: () => ({ usable: false }) }));
vi.mock('@/pages/nutbot/NutBot', () => ({ NutBotHost: () => null }));

afterEach(() => { cleanup(); copyText.mockReset(); });

it('shows a copy confirmation without adding it to the bell or its unread count', async () => {
  copyText.mockResolvedValue(true);
  const user = userEvent.setup();
  render(<ToastProvider><Shell>Games page</Shell></ToastProvider>);

  await user.click(screen.getByRole('button', { name: 'Copy link to this view' }));
  expect(copyText).toHaveBeenCalledWith(location.href);
  expect(document.querySelector('.toasts')).toContainElement(await screen.findByText('Link copied'));

  await user.click(screen.getByRole('button', { name: 'Notifications' }));
  const history = within(screen.getByRole('dialog'));
  expect(history.getByText('No notifications')).toBeVisible();
  expect(history.queryByText('Link copied')).not.toBeInTheDocument();
});

it('keeps a clipboard failure in the notification history', async () => {
  copyText.mockResolvedValue(false);
  const user = userEvent.setup();
  render(<ToastProvider><Shell>Games page</Shell></ToastProvider>);

  await user.click(screen.getByRole('button', { name: 'Copy link to this view' }));
  await user.click(await screen.findByRole('button', { name: 'Notifications, 1 unread' }));
  expect(within(screen.getByRole('dialog')).getByText(/Copy failed/)).toBeVisible();
});
