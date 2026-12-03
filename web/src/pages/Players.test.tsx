import { readFileSync } from 'node:fs';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ToastProvider } from '@avn/ui';
import type { Game, PlayersResult } from '@/lib/types';
import { PlayersPage } from './Players';

const { read } = vi.hoisted(() => ({ read: vi.fn() }));
const styles = readFileSync('src/styles/app.css', 'utf8');
vi.mock('@/api', () => ({
  useRead: (path: string) => ({ data: read(path) }),
  freshness: { subscribe: () => () => {}, get: () => 0 }, markFresh: () => {}, refreshAll: vi.fn(),
}));
vi.mock('@tanstack/react-router', () => ({
  useNavigate: () => vi.fn(), useSearch: () => ({}), Link: ({ children }: { children: React.ReactNode }) => <a href="#player">{children}</a>,
}));
vi.mock('@/components/Filters', async (original) => ({
  ...await original<typeof import('@/components/Filters')>(), FilterBar: () => null,
}));
vi.mock('./players/Groups', () => ({ GroupBar: () => null, GroupsMenu: () => null, libraryPath: () => '/library' }));
vi.mock('./player/PlayerView', () => ({ PlayerPage: () => null }));

const game = { id: 'players-test', name: 'Test game' } as Game;
const key = `avn-players-view-${game.id}`;
const time = '2026-10-01T10:00:00Z';
const result: PlayersResult = {
  total: 1, players: [{ player: 'install-0123', metrics: [3, 7], events: 50, sessions: 3, avg_session_seconds: 10, total_play_seconds: 30, first_seen: time, last_seen: time, app_version: '1.0', country: 'PK', platform: 'android', environment: 'production', has_user_id: false }],
};

function draw(data: PlayersResult = result) {
  read.mockImplementation((path: string) => path.includes('/insights/players?') ? data : undefined);
  render(<ToastProvider><PlayersPage game={game} /></ToastProvider>);
}

const headings = () => screen.getAllByRole('columnheader').map((header) => header.querySelector('button')?.firstChild?.textContent);
const only = (label: string) => ({ event: 'level_start', param: '', op: 'eq', value: '', agg: 'count', label });

afterEach(() => { localStorage.removeItem(key); });

describe('Players page column controls', () => {
  it('undoes only the removal, restoring its position and keeping the later rename and sort', async () => {
    localStorage.setItem(key, JSON.stringify({ metrics: [only('First column'), only('Second column')], sort: 'metric1', order: 'asc' }));
    draw();
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: 'Remove the column “First column”' }));
    expect(screen.getByRole('columnheader', { name: /Second column/ })).toHaveAttribute('aria-sort', 'ascending');
    await user.click(within(screen.getByRole('group', { name: 'Added columns' })).getByRole('button', { name: 'Second column' }));
    const name = screen.getByRole('textbox', { name: 'Column name' });
    await user.clear(name);
    await user.type(name, 'Renamed');
    await user.click(screen.getByRole('button', { name: 'Save column' }));
    await user.click(await screen.findByRole('button', { name: 'Undo' }));
    const chips = within(screen.getByRole('group', { name: 'Added columns' }));
    expect(chips.getAllByRole('button', { expanded: false }).map((chip) => chip.textContent)).toEqual(['First column', 'Renamed']);
    expect(headings()).toContain('First column');
    expect(screen.getByRole('columnheader', { name: /Renamed/ })).toHaveAttribute('aria-sort', 'ascending');
  });

  it('hides, reorders and resets added and built-in columns through the same menu', async () => {
    localStorage.setItem(key, JSON.stringify({ columns: ['events', 'last_seen', 'country'], metrics: [only('Screen visits')] }));
    draw();
    const user = userEvent.setup();
    expect(headings()).toEqual(['Player', 'Events', 'Last active', 'Screen visits', 'Country']);
    await user.click(screen.getByRole('button', { name: /^Columns/ }));
    const check = screen.getByRole('checkbox', { name: 'Screen visits' });
    expect(check).toBeChecked();
    await user.click(check);
    expect(headings()).not.toContain('Screen visits');
    await user.click(screen.getByRole('checkbox', { name: 'Screen visits' }));
    await user.click(screen.getByRole('button', { name: 'Move Screen visits up' }));
    expect(headings()).toEqual(['Player', 'Events', 'Screen visits', 'Last active', 'Country']);
    expect(within(screen.getAllByRole('row')[1]!).getAllByRole('cell')[2]).toHaveTextContent('3');
    await user.click(screen.getByRole('button', { name: 'Move Events down' }));
    expect(headings()).toEqual(['Player', 'Screen visits', 'Events', 'Last active', 'Country']);
    await user.click(screen.getByRole('button', { name: 'Reset' }));
    expect(headings().slice(-2)).toEqual(['Screen visits', 'Country']);
  });

  it('keeps the labelled search, Add column and Columns together when player chips exist', () => {
    localStorage.setItem(key, JSON.stringify({ metrics: [only('Screen visits')] }));
    draw();
    const search = screen.getByRole('searchbox', { name: 'Search players' });
    const header = search.closest('.players-head');
    const add = screen.getByRole('button', { name: 'Add column' });
    expect(add).toHaveTextContent('Add column');
    expect(add.parentElement).toBe(header);
    expect(screen.getByRole('button', { name: /^Columns/ }).parentElement).toBe(header);
    expect(screen.getByRole('group', { name: 'Added columns' })).not.toContainElement(add);
    expect(styles).toMatch(/\.col-chips \{[^}]*flex: 1 0 100%;/);
    expect(styles).toMatch(/\.players-head > \.fresh \{ display: none; \}/);
    expect(styles).not.toMatch(/\.col-add-word\s*\{[^}]*display:\s*none/);
  });

  it('gives the short empty-list hint', () => {
    draw({ total: 0, players: [] });
    expect(screen.getByRole('heading', { name: 'No players' })).toBeInTheDocument();
    expect(screen.getByText('Try a different date range or clear your filters.')).toBeInTheDocument();
  });
});
