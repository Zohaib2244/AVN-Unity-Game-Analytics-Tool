// The Player tab's summary: the numbers as given, and plain words where a game sends nothing.
import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { PlayerSummaryData } from '@/lib/types';
import { firstTryShare, levelsPerAd, plain, PlayerSummaryView } from './PlayerSummary';

const base: PlayerSummaryData = {
  player: 'p1', events_counted: 100, partial: false, first_seen: '2026-10-28T10:00:00+00:00', last_seen: '2026-10-30T10:00:00+00:00',
  sessions: { count: 12, active_days: 3, per_day: [['2026-10-28', 5], ['2026-10-29', 4], ['2026-10-30', 3]] },
  ads: { formats: { Interstitial: { shown: 71, closed: 62, failed: 5, rewarded: 0, placements: { level_interstitial: 69 }, reasons: { Timeout: 4 } }, Rewarded: { shown: 22, closed: 19, failed: 2, rewarded: 17, placements: {}, reasons: {} } }, shown: 93, failed: 7, average_seconds_on_screen: 27 },
  levels: { cleared: 622, highest: 875, clears: 622, fails: 42, left: 11, first_try_clears: 585, average_seconds: 20, median_seconds: 15, fastest_seconds: 1, slowest_seconds: 934, average_moves: 23.6, restarts: 23, revives: 28, pace: [[1, 10], [2, 30], [3, 20]], hardest: [{ level: 313, bad_attempts: 6, cleared: true }] },
  economy: { balances: { coins: 6795 }, balance_history: [], earned: { level_reward: 13020 }, spent: { extra_balls: 4750 }, inventory: { bomb: 0, rockets: 1 }, flags: { has_purchased: 0 }, save_level: 665 },
  powerups: { used: { bomb: 11 }, obtained: [{ powerup: 'bomb', source: 'RewardedAd', count: 5 }] },
  screens: { main_menu: 10 }, background: { Ad: 117, Player: 56 }, tutorials: { shown: 0, completed: 0 }, shop_taps: 2, levels_ended_by_kill: 11,
};

describe('PlayerSummaryView', () => {
  it('shows the headline numbers (the ads are the shared ad widgets, tested with them)', () => {
    render(<PlayerSummaryView data={base} />);
    const tiles = document.querySelector('.ps-tiles') as HTMLElement;
    expect(within(tiles).getByText('Levels cleared').parentElement).toHaveTextContent('622');
    expect(within(tiles).getByText('Ads seen').parentElement).toHaveTextContent('93');
    expect(screen.queryByRole('heading', { name: 'Ads' })).not.toBeInTheDocument(); // no ad scope given
  });

  it('puts wallet, habits and settings before levels and earnings', () => {
    const settings = { opened: 1, switches: {}, taps: {}, changes: [], changes_total: 0, remote_config: {} };
    render(<PlayerSummaryView data={{ ...base, settings, money: { total: 1, per_day: [['2026-10-28', 1]] } }} />);
    const order = screen.getAllByRole('heading', { level: 3 }).map((heading) => heading.textContent ?? '');
    const at = (word: string) => order.findIndex((text) => text.startsWith(word));
    expect(at('Wallet')).toBeLessThan(at('Levels'));
    expect(at('Sessions and habits')).toBeLessThan(at('Earned and cost'));
    expect(at('Settings')).toBeLessThan(at('Levels'));
  });

  it('shows what the player switched in settings and the config they got', () => {
    const settings = { opened: 3, switches: { vibration: 'off', sfx: 'off', music: 'on' }, taps: { home: 2 }, changes: [{ at: '2026-10-28T10:00:00+00:00', action: 'vibration_off', level: 22 }], changes_total: 1, remote_config: { RC_INTER_AD_DELAY: 30, RC_ENABLE_APP_OPEN_AD: true } };
    render(<PlayerSummaryView data={{ ...base, settings }} />);
    const card = screen.getByRole('heading', { name: /^Settings/ }).closest('section')!;
    expect(within(card).getByText('Vibration').parentElement).toHaveTextContent('Vibrationoff');
    expect(within(card).getByText('Sound effects').parentElement).toHaveTextContent('Sound effectsoff');
    expect(within(card).getByText('Turned vibration off')).toBeInTheDocument();
    expect(within(card).getByText('Inter ad delay').parentElement).toHaveTextContent('30');
    expect(within(card).getByText('Enable app open ad').parentElement).toHaveTextContent('on');
  });

  it('shows whether the player got their remote config: launches by source, failed fetches by reason, the latest few', () => {
    const config_fetch = { launches: 5, sources: { fresh: 3, cached: 1, default: 1 }, failed: 2, failure_reasons: { offline: 2 }, rejected_values: 0, config_version: 7, median_ms: 84.5, last_at: '2026-10-30T10:00:00+00:00', recent: [{ at: '2026-10-30T10:00:00+00:00', result: 'fresh', version: 7, ms: 120 }, { at: '2026-10-29T10:00:00+00:00', result: 'failed', reason: 'offline' }] };
    render(<PlayerSummaryView data={{ ...base, config_fetch }} />);
    const card = screen.getByRole('heading', { name: /^Remote config fetch/ }).closest('section')!;
    expect(card).toHaveTextContent('on version 7');
    expect(card).toHaveTextContent('5 launches got config, 2 fetches failed · median fetch 84.5 ms');
    expect(within(card).getByText('Fresh').parentElement).toHaveTextContent('Fresh3');
    expect(within(card).getByText('Built-in default').parentElement).toHaveTextContent('Built-in default1');
    expect(within(card).getByText('Failed: no network').parentElement).toHaveTextContent('Failed: no network2');
    expect(within(card).getByText('Fetch failed: no network')).toBeInTheDocument();
    expect(within(card).getByText(/Fresh · v7/)).toBeInTheDocument();
    expect(card).toHaveTextContent('Latest 2 of 7');
  });

  it('says so, in words, when a player has no config reports', () => {
    const config_fetch = { launches: 0, sources: {}, failed: 0, failure_reasons: {}, rejected_values: 0, config_version: null, median_ms: null, last_at: null, recent: [] };
    render(<PlayerSummaryView data={{ ...base, config_fetch }} />);
    expect(screen.getByText(/No config reports from this player/)).toBeInTheDocument();
  });

  it('says so, in words, when the game sends no levels or economy', () => {
    const empty: PlayerSummaryData = { ...base, ads: { formats: {}, shown: 0, failed: 0, average_seconds_on_screen: null }, levels: { ...base.levels, cleared: 0, highest: null, hardest: [], pace: [] }, economy: { ...base.economy, balances: {}, earned: {}, spent: {}, inventory: {} }, powerups: { used: {}, obtained: [] } };
    render(<PlayerSummaryView data={empty} />);
    expect(screen.getByText('No level events from this player.')).toBeInTheDocument();
    expect(screen.getByText('No economy or powerup events from this player.')).toBeInTheDocument();
  });

  it('warns when only the latest events were counted', () => {
    render(<PlayerSummaryView data={{ ...base, partial: true, events_counted: 120000 }} />);
    expect(screen.getByRole('status')).toHaveTextContent('latest 120,000');
  });
});

describe('helpers', () => {
  it('reads levels per ad and the first-try share', () => {
    expect(levelsPerAd(622, 93)).toBe('1 per 6.7 levels');
    expect(levelsPerAd(0, 5)).toBeNull();
    expect(firstTryShare(585, 622)).toBe('585 · 94%');
    expect(firstTryShare(0, 0)).toBe('—');
    expect(plain('level_reward')).toBe('Level reward');
  });
});
