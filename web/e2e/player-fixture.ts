import type { Page } from '@playwright/test';
export { test, expect } from '@playwright/test';

// Synthetic responses keep the browser regression independent of stored games and dates.
/** Three sessions of the kinds of event a game sends: levels with a state, ads by type, economy, tutorial. */
function richJourney(at: string) {
  const events: Array<{ event_id: string; name: string; client_ts: string; session_id: string; level: number | null; params: Record<string, unknown> }> = [];
  const add = (session: number, offset: number, name: string, params: Record<string, unknown>, level: number | null = null) =>
    events.push({ event_id: `rich-${events.length}`, name, client_ts: new Date(Date.parse(at) + session * 3600_000 + offset * 1000).toISOString(), session_id: `session-${session}`, level, params });
  for (let session = 0; session < 3; session++) {
    let t = 0;
    for (let level = 1 + session * 4; level < 5 + session * 4; level++) {
      add(session, t += 2, 'LEVEL_ANALYSIS', { ATTEMPT: 1, LEVEL_NUMBER: level, SECONDS: 0, STATE: 'Started', BALLS_START: 80 }, level);
      if (level % 3 === 0) add(session, t += 15, 'LEVEL_ANALYSIS', { ATTEMPT: 1, LEVEL_NUMBER: level, SECONDS: 15, STATE: 'Failed' }, level);
      add(session, t += 20, 'LEVEL_ANALYSIS', { ATTEMPT: 1, LEVEL_NUMBER: level, SECONDS: 20, STATE: 'Completed' }, level);
      add(session, t += 1, 'LEVEL_ANALYSIS', { LEVEL_NUMBER: level, ACTION: 'Next', STATE: 'Choice' }, level);
      add(session, t, 'ECONOMY_ANALYSIS', { CURRENCY: 'coins', AMOUNT: 20, BALANCE: 550 + level, SOURCE: 'level_reward', STATE: 'Earned' }, level);
      if (level % 2 === 0) add(session, t += 3, 'AD_ANALYSIS', { AD_TYPE: level % 4 === 0 ? 'rewarded' : 'interstitial', STAGE: 'shown' });
    }
    add(session, t += 5, 'TUTORIAL_ANALYSIS', { TUTORIAL: 'powerup_auto_shoot', STATE: 'Shown', LEVEL_NUMBER: 5 });
  }
  return events;
}

export async function installPlayerFixture(page: Page, options: { levelCount?: number; rich?: boolean } = {}): Promise<void> {
  const at = '2026-10-24T10:00:00Z';
  const game = { id: 'viewer-game', name: 'Viewer test', bundle_id: 'com.example.viewer', platform: 'android', created_at: at, workspace_id: 'test' };
  const players = ['player-one', 'player-two'].map((player) => ({ player, events: 40, sessions: 1, avg_session_seconds: 780, total_play_seconds: 780, first_seen: at, last_seen: at, platform: 'android', app_version: '1.4.2', country: 'GB', environment: 'production', has_user_id: false, metrics: [] }));
  await page.route('**/v1/**', async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith('/insights/group-library')) { await route.fulfill({ json: [] }); return; }
    let json: unknown = {};
    if (path === '/v1/me') json = { is_admin: true, can_manage_team: true, workspaces: [{ id: 'test', name: 'Test', role: 'admin' }], email: '', name: 'Test admin', source: 'local' };
    else if (path === '/v1/nutbot') json = { enabled: false, harnesses: [] };
    else if (path === '/v1/overview') json = { games: [game], events: 80, today: 80, dau_today: 2, anonymous_today: 0, active_keys: 1, analytics_thresholds: { levels_min_players: 1, funnels_min_players: 1, retention_min_users: 1 } };
    else if (path.endsWith('/facets')) json = { latest_app_version: '1.4.2', app_version: [{ value: '1.4.2', players: 2 }] };
    else if (path.endsWith('/catalog')) json = { events: [] };
    else if (path.endsWith('/players') && !path.includes('/levels/')) json = { total: 2, players };
    else if (path.endsWith('/levels/features')) json = { levels: [
      { level: 11, started: 100, dropped: 20, left_session: 30, drop_available: true, low_sample: false, things: { ads: { Interstitial: { players: 62, times: 87, dropped: 17, left_session: 24, right_after: 12 }, Rewarded: { players: 9, times: 9, dropped: 1, left_session: 2, right_after: 0 } }, powerups: { shuffle: { players: 20, times: 31, dropped: 2, left_session: 4, right_after: 0 } }, fails: { OutOfMoves: { players: 30, times: 41, dropped: 9, left_session: 12, right_after: 4 } } } },
      { level: 12, started: 40, dropped: 4, left_session: 8, drop_available: true, low_sample: false, things: { ads: { Rewarded: { players: 14, times: 22, dropped: 1, left_session: 2, right_after: 0 } } } },
    ], kinds: { ads: ['Interstitial', 'Rewarded'], powerups: ['shuffle'], fails: ['OutOfMoves'] }, context: { minimum_players: 1 } };
    else if (path.endsWith('/levels')) {
      const levels = Array.from({ length: options.levelCount ?? 1 }, (_, index) => ({ level: options.levelCount ? index + 1 : 12, started: 2, completed: 0, completion: 0, tries_per_player: 1, fails: 2, restarts: 0, median_seconds: 30, low_sample: false, transition: { available: true, next_level: options.levelCount ? index + 2 : 13, drop_percent: 100, total_drop: 2, left: 2, finished_stopped: 0, kept_going: 0, unknown_progress: 0, net_change: -2 } }));
      const level = url.searchParams.get('level');
      const offset = Number(url.searchParams.get('offset') ?? 0);
      const limit = Number(url.searchParams.get('limit') ?? 100);
      const at = levels.findIndex((row) => row.level === Number(level));
      const context = { anonymous_events: 0, minimum_players: 1, low_sample_levels: 0 };
      json = url.searchParams.get('view') === 'summary' ? { levels }
        : url.searchParams.get('view') === 'position' ? { index: at < 0 ? null : at }
        : level !== null ? { levels: at < 0 ? [] : levels.slice(at, at + 1), context, neighbors: { previous: levels[at - 1]?.level, next: levels[at + 1]?.level } }
        : { levels: levels.slice(offset, offset + limit), context, total: levels.length, offset, drops: [[100, levels.length]] };
    }
    else if (path.endsWith('/levels/players')) json = { level: 12, group: 'left', total: 2, offset: 0, counts: { left: 2, finished_stopped: 0, kept_going: 0 }, last_actions: [], players: players.map((p) => ({ player: p.player, tries: 1, fails: 1, completed: false, exit_at: at, exit_event: 'level_fail', last_action: 'Level failed', next_action: 'Menu', last_event: null, session_seconds: 780, last_seen: at, came_back: false, app_version: '1.4.2' })) };
    else if (path.endsWith('/player-summary')) json = {
      player: url.searchParams.get('player'), events_counted: 40, partial: false, first_seen: at, last_seen: at,
      sessions: { count: 3, active_days: 1, per_day: [['2026-10-24', 3]] },
      ads: { formats: {}, shown: 0, failed: 0, average_seconds_on_screen: null },
      levels: { cleared: 4, highest: 12, clears: 4, fails: 2, left: 1, first_try_clears: 3, average_seconds: 30, median_seconds: 30, fastest_seconds: 15, slowest_seconds: 60, average_moves: null, restarts: 0, revives: 0, pace: [[1, 30]], hardest: [] },
      economy: { balances: {}, balance_history: [], earned: {}, spent: {}, inventory: {}, flags: {}, save_level: null },
      powerups: { used: {}, obtained: [] }, screens: {}, background: {}, tutorials: { shown: 0, completed: 0 }, shop_taps: 0, levels_ended_by_kill: 0,
    };
    else if (path.endsWith('/story')) json = { sessions: 1, events: 40, first_seen: at, last_seen: at, total_play_seconds: 780, average_session_seconds: 780, highest_level: 12, info: { device_id: url.searchParams.get('player'), platform: 'android', app_version: '1.4.2', properties: { device_model: 'Pixel 8' } } };
    else if (path.endsWith('/journey') && options.rich) json = { snapshot: 40, truncated: false, events: richJourney(at) };
    else if (path.endsWith('/journey')) json = { snapshot: 40, truncated: false, events: Array.from({ length: 40 }, (_, index) => ({ event_id: `event-${index}`, name: index % 2 ? 'level_fail' : 'level_start', client_ts: new Date(Date.parse(at) + index * 20000).toISOString(), session_id: 'session-one', level: 12, params: { level: 12, reason: 'out_of_moves', score: 1200 } })) };
    await route.fulfill({ json });
  });
}
