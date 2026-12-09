import { beforeEach, describe, expect, it } from 'vitest';
import type { ActiveFilters } from '@/lib/filters';
import { storeSet } from '@/lib/store';
import { DRILL_PAGE, navigationKey } from './levelMath';
import { activeViewKey, drillPagePath, drillPath, drillQuery, featuresPath, isCompareView, levelChartPath, levelRangesPath, levelDetailPath, levelPositionPath, levelsPath, levelsPrefetchPath, levelsQuery, listPath, releaseFacetsPath, releasePath, releasesKey, savedViewsKey } from './levelPaths';

const game = { id: 'g1' };
const state: ActiveFilters = {
  range: { from: '2024-03-01', to: '2024-03-07', preset: 'custom' }, timezone: 'utc', hideTest: true, versionMode: 'all',
  environment: [], app_version: [], build: [], country: [], platform: [],
};
const params = (url: string): URLSearchParams => new URL(`http://x${url}`).searchParams;

beforeEach(() => localStorage.clear());

describe('keys kept in this browser', () => {
  it('uses the old names, one set per game', () => {
    expect(navigationKey(game)).toBe('avn-level-nav-g1');
    expect(savedViewsKey(game)).toBe('avn-level-views-g1');
    expect(activeViewKey(game)).toBe('avn-level-active-view-g1');
    expect(releasesKey(game)).toBe('avn-level-tools-g1');
  });
  it('treats "explore" as the old name of Compare releases', () => {
    expect(isCompareView('compare')).toBe(true);
    expect(isCompareView('explore')).toBe(true);
    expect(isCompareView('table')).toBe(false);
    expect(isCompareView(null)).toBe(false);
  });
});

describe('addresses the Levels page asks for', () => {
  it('keeps the return option on summaries, features, paged/exported players and comparisons', () => {
    const drill = { group: 'came_back_later' as const, sort: 'exit_at' as const, lastAction: null };
    const paths = [
      levelsPath(game, state, 'first_session', true),
      featuresPath(game, state, 'first_session', true),
      drillPagePath(game, state, 'first_session', 12, drill, 50, true),
      drillPath(game, state, 'first_session', 12, drill, { limit: 2000 }, true),
      releasePath(game, state, '1.4', true, 'first_session'),
    ];
    for (const path of paths) {
      expect(params(path).get('exclude_returners')).toBe('true');
      expect(params(path).get('scope')).toBe('first_session');
    }
    expect(params(featuresPath(game, state, 'all')).get('shape')).toBe('columns');
    expect(levelsQuery(state, 'all').has('exclude_returners')).toBe(false);
    storeSet(navigationKey(game), { scope: 'first_session', excludeReturners: true });
    expect(params(levelsPrefetchPath(game)).get('exclude_returners')).toBe('true');
  });
  it('opens the list at the game\'s levels section', () => {
    expect(listPath(game)).toBe('/games/g1/levels');
  });
  it('adds the scope only for new players', () => {
    expect(levelsQuery(state, 'first_session').get('scope')).toBe('first_session');
    expect(levelsQuery(state, 'all').has('scope')).toBe(false);
  });
  it('asks for the levels of the dates and filters', () => {
    const url = levelsPath(game, state, 'all');
    expect(url.startsWith('/v1/games/g1/insights/levels?')).toBe(true);
    expect(params(url).get('start')).toBe('2024-03-01');
    expect(params(url).get('end')).toBe('2024-03-07');
    expect(params(url).get('tz_offset')).toBe('0');
    expect(params(url).getAll('not_env')).toEqual(['editor', 'development', 'test', 'debug']);
  });
  it('groups the rarely reached levels of the Level flow chart and the features tab, never a release comparison', () => {
    const base = levelsPath(game, state, 'all');
    expect(params(levelRangesPath(base)).get('group_tail')).toBe('true');
    expect(params(levelRangesPath(base)).get('view')).toBe('summary');
    expect(params(featuresPath(game, state, 'all')).get('group_tail')).toBe('true');
    for (const path of [base, levelRowsPath(base, 'level', 100), levelChartPath(base), releasePath(game, state, '1.0')]) expect(params(path).has('group_tail')).toBe(false);
  });
  it('skips the level labels (top power-ups and other events) in every Levels read, and only there', () => {
    const base = levelsPath(game, state, 'all');
    for (const path of [base, levelRowsPath(base, 'level', 100), levelDetailPath(base, 3), levelChartPath(base), levelPositionPath(base, 3, 'drop'), releasePath(game, state, '1.0')]) {
      expect(params(path).get('labels')).toBe('false');
    }
    expect(params(featuresPath(game, state, 'all')).has('labels')).toBe(false);
    expect(drillQuery(state, 'all', 3, { group: 'left', sort: 'exit_at', lastAction: null }).has('labels')).toBe(false);
  });
});

describe('the players behind a level', () => {
  it('names the level, group and order, and the last action only when one is picked', () => {
    const plain = drillQuery(state, 'all', 12, { group: 'left', sort: 'exit_at', lastAction: null });
    expect(plain.get('level')).toBe('12');
    expect(plain.get('group')).toBe('left');
    expect(plain.get('sort')).toBe('exit_at');
    expect(plain.has('last_action')).toBe(false);
    const picked = drillQuery(state, 'first_session', 12, { group: 'finished_stopped', sort: 'tries', lastAction: 'Pressed back' });
    expect(picked.get('last_action')).toBe('Pressed back');
    expect(picked.get('scope')).toBe('first_session');
  });
  it('names a cause of ending, and how it ended only together with the cause', () => {
    const cause = drillQuery(state, 'all', 12, { group: 'left', sort: 'exit_at', lastAction: null, cause: 'interstitial ad', ending: 'seen:around' });
    expect(cause.get('cause')).toBe('interstitial ad');
    expect(cause.get('ending')).toBe('seen:around');
    const stale = drillQuery(state, 'all', 12, { group: 'left', sort: 'exit_at', lastAction: null, cause: null, ending: 'seen:around' });
    expect(stale.has('cause')).toBe(false);
    expect(stale.has('ending')).toBe(false);
  });
  it('is the players endpoint, and one page is DRILL_PAGE players from an offset', () => {
    expect(drillPath(game, state, 'all', 3, { group: 'straight_on', sort: 'exit_at', lastAction: null }).startsWith('/v1/games/g1/insights/levels/players?')).toBe(true);
    const page = drillPagePath(game, state, 'all', 3, { group: 'left', sort: 'exit_at', lastAction: null }, 100);
    expect(params(page).get('offset')).toBe('100');
    expect(params(page).get('limit')).toBe(String(DRILL_PAGE));
  });
});

describe('Compare releases requests', () => {
  it('asks for the releases the dates contain, with the same timezone', () => {
    const url = releaseFacetsPath(game, state);
    expect(url.startsWith('/v1/games/g1/insights/facets?')).toBe(true);
    expect(params(url).get('start')).toBe('2024-03-01');
    expect(params(url).get('tz_offset')).toBe('0');
  });
  it('replaces the app version with the release being compared', () => {
    const url = releasePath(game, { ...state, app_version: ['1.9'], environment: ['live'] }, '1.10');
    expect(params(url).getAll('version')).toEqual(['1.10']);
    expect(params(url).getAll('env')).toEqual(['live']);
    expect(params(url).has('not_env')).toBe(false);
  });
});

describe('the first request of the page', () => {
  it('asks for Level Flow even when an old browser still remembers another view', () => {
    storeSet('avn-levels-view-g1', 'compare');
    expect(levelsPrefetchPath(game).startsWith('/v1/games/g1/insights/levels?')).toBe(true);
  });
  it('asks for the level table, with the new-players scope when that is remembered', () => {
    expect(levelsPrefetchPath(game).startsWith('/v1/games/g1/insights/levels?')).toBe(true);
    expect(levelsPrefetchPath(game)).not.toContain('scope=');
    storeSet(navigationKey(game), { sort: 'level', pageSize: '50', scope: 'first_session' });
    expect(levelsPrefetchPath(game)).toContain('scope=first_session');
  });
});
import { levelRowsPath } from './levelPaths';

it('uses the chosen server sort and offset for every request', () => {
  const base = '/v1/games/g1/insights/levels?start=2026-10-01&platform=android&scope=first_session';
  const first = new URL(levelRowsPath(base, 'drop', 25), 'http://example.test');
  const next = new URL(levelRowsPath(base, 'drop', 25, 25), 'http://example.test');
  expect(Object.fromEntries(first.searchParams)).toEqual({
    start: '2026-10-01', platform: 'android', scope: 'first_session', sort: 'drop', limit: '25', offset: '0',
  });
  expect(Object.fromEntries(next.searchParams)).toEqual({ ...Object.fromEntries(first.searchParams), offset: '25' });
});
