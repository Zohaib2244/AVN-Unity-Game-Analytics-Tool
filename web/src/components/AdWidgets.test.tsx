import type { ReactNode } from 'react';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AdFailureDetail, AdFailureRow, Game } from '@/lib/types';
import { AdFailuresPanel } from './AdWidgets';

const { rows, detail } = vi.hoisted(() => {
  const at = '2026-11-07T12:00:00Z';
  const rows: AdFailureRow[] = [
    { format: 'Interstitial', kind: 'load_failed', reason: 'No fill', times: 8, players: 5, late: 0, first_seen: at, last_seen: at },
    { format: 'Rewarded', kind: 'blocked', reason: 'Cooldown', times: 3, players: 2, late: 0, first_seen: at, last_seen: at },
  ];
  const detail: Omit<AdFailureDetail, keyof AdFailureRow> = {
    available: true, late_share: 0, late_baseline: 0, late_after_seconds: 120, load_seconds: 2.1,
    level_low: 5, level_high: 12, level_median: 8,
    when: { unit: 'hour', points: [{ at: at.slice(0, 13), times: 8 }] },
    ad_units: [], countries: [], versions: [], placements: [], top_players: [],
    latest: [
      { client_ts: at, player: 'abcdef1234567890', country: 'BR', level: 6, app_version: '1.5.0', ad_unit: null, sent_after_seconds: 600 },
      { client_ts: at, player: '0987654321fedcba', country: null, level: null, app_version: null, ad_unit: null, sent_after_seconds: 3 },
    ],
  };
  return { rows, detail };
});

vi.mock('@tanstack/react-router', () => ({
  Link: ({ children, className }: { children: ReactNode; className?: string }) => <a href="#player" className={className}>{children}</a>,
}));

vi.mock('@/api', () => ({
  useRead: (path: string) => {
    const url = new URL(path, window.location.origin);
    const row = rows.find((item) => item.reason === url.searchParams.get('reason'));
    return { data: row ? { ...row, ...detail } : { available: true, rows, late_baseline: 0 }, isFetching: false };
  },
}));

const scope = { game: { id: 'g1' } as Game, query: new URLSearchParams() };
const panel = () => <AdFailuresPanel scope={scope} narrow={{ format: '', kind: '' }} onNarrow={() => {}} />;

afterEach(() => vi.restoreAllMocks());

describe('Failures and blocks', () => {
  it('keeps the list beside the detail and moves the selection with arrow keys', async () => {
    const user = userEvent.setup();
    render(panel());
    const list = screen.getByRole('region', { name: 'Failures and blocks' });
    const detail = screen.getByRole('region', { name: 'Failure details' });
    expect(list.nextElementSibling).toBe(detail);
    expect(detail).toHaveTextContent('Select a failure or block.');

    const first = within(list).getByRole('button', { name: 'No fill' });
    await user.click(within(list).getByRole('cell', { name: 'Interstitial' }));
    expect(first).toHaveFocus();
    expect(first).toHaveAttribute('aria-current', 'true');
    expect(within(detail).getByText('No fill')).toBeVisible();

    await user.keyboard('{ArrowDown}');
    const second = within(list).getByRole('button', { name: 'Cooldown' });
    expect(second).toHaveFocus();
    expect(second).toHaveAttribute('aria-current', 'true');
    expect(first).not.toHaveAttribute('aria-current');
    expect(within(detail).getByText('Cooldown')).toBeVisible();
    expect(within(list).getAllByRole('row')).toHaveLength(3);

    await user.type(within(list).getByRole('searchbox'), 'no fill');
    expect(within(list).queryByRole('button', { name: 'Cooldown' })).not.toBeInTheDocument();
    expect(detail).toHaveTextContent('Select a failure or block.');
  });

  it('lists the latest events with every field, on two lines that fit a side panel', async () => {
    const user = userEvent.setup();
    render(panel());
    await user.click(screen.getByRole('button', { name: 'No fill' }));
    const items = within(screen.getByRole('region', { name: 'Failure details' })).getAllByRole('listitem');
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent('arrived 10 min late');
    expect(items[0]).toHaveTextContent('abcdef12…');
    expect(items[0]).toHaveTextContent('Brazil');
    expect(items[0]).toHaveTextContent('Level 6');
    expect(items[0]).toHaveTextContent('Version 1.5.0');
    expect(items[1]).toHaveTextContent('arrived on time');
    expect(items[1]).toHaveTextContent('No country');
    expect(items[1]).toHaveTextContent('No level');
    expect(items[1]).toHaveTextContent('No version');
  });

  it('opens the shared phone drawer and returns focus to the list when closed', async () => {
    const original = window.matchMedia;
    vi.spyOn(window, 'matchMedia').mockImplementation((query) => ({ ...original(query), matches: query === '(max-width: 620px)' }));
    const user = userEvent.setup();
    render(panel());
    const list = screen.getByRole('region', { name: 'Failures and blocks' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    // Phone: the kind sits under the format instead of in its own column.
    expect(within(list).queryByRole('columnheader', { name: 'Kind' })).not.toBeInTheDocument();
    expect(within(list).getByRole('cell', { name: 'Rewarded Blocked' })).toBeInTheDocument();
    const reason = within(list).getByRole('button', { name: 'Cooldown' });
    await user.click(reason);

    const drawer = screen.getByRole('dialog', { name: 'Rewarded · Blocked' });
    expect(drawer).toHaveClass('drawer');
    expect(within(drawer).getByText('Cooldown')).toBeVisible();
    expect(list).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Failure details' })).not.toBeInTheDocument();
    await user.click(within(drawer).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(reason).toHaveFocus();
  });
});
