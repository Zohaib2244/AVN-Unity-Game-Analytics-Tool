import { describe, expect, it } from 'vitest';
import { dayRanges, gameLabel, taskLabel, usageFindings, visibleOutcomes, type UsageRead, type UsageReport } from './model';

const read: UsageRead = {
  what: 'get_level_progress', surface: 'nutbot', game: 'Demo', platform: 'android', game_id: 'demo',
  count: 4, total_ms: 1200, p95_ms: 500, failures: { too_many: 2, error: 0 },
};
const empty: UsageReport = {
  days: 30, keep_days: 45, totals: { count: 0, failed: 0 }, by_game: [], by_surface: [],
  by_what: [], actors: [], slowest: [], failing: [], reads_events: [],
};

describe('usage breakdown', () => {
  it('labels only the declared route or tool', () => {
    expect(taskLabel('/v1/games/{game_id}/insights/acquisition/cohorts')).toBe('Acquisition · Cohorts');
    expect(taskLabel('/v1/db-health')).toBe('Server status · Databases');
    expect(taskLabel('/v1/games/{game_id}/insights/something-new')).toBe('Something new');
    expect(taskLabel('get_ltv')).toBe('Lifetime value');
    expect(taskLabel('/mcp/{url_secret}')).toBe('MCP request');
    expect(taskLabel('get_level_progress')).toBe('Level progress');
  });

  it('summarizes who uses what, which reads are slow, and which fail', () => {
    const report: UsageReport = {
      ...empty, actors: [{ ...read, actor: 'Analyst' }], slowest: [read],
      failing: [{ ...read, what: 'count_events' }],
    };
    expect(usageFindings(report)).toEqual([
      'Analyst uses Level progress most.',
      'Level progress had the slowest response times.',
      'Count events failed most often.',
    ]);
  });

  it('uses aggregate activity when account detail has expired', () => {
    expect(usageFindings({ ...empty, by_what: [read] })).toEqual([
      'Level progress was used most.', 'No failed reads.',
    ]);
    expect(usageFindings(empty)).toContain('No usage recorded.');
    expect(usageFindings(empty, 'failures')).not.toContain('No failed reads.');
  });

  it('leaves out the sentence a tab’s own table already says', () => {
    const report: UsageReport = { ...empty, actors: [{ ...read, actor: 'Analyst' }], slowest: [read], failing: [read] };
    expect(usageFindings(report, 'speed')).toEqual(['Analyst uses Level progress most.', 'Level progress failed most often.']);
    expect(usageFindings(report, 'failures')).toEqual(['Analyst uses Level progress most.', 'Level progress had the slowest response times.']);
  });

  it('offers only ranges inside the days accounts are kept', () => {
    expect(dayRanges(45)).toEqual([7, 30, 45]);
    expect(dayRanges(90)).toEqual([7, 30, 90]);
    expect(dayRanges(3)).toEqual([3]);
  });

  it('words platforms the way the rest of the app does', () => {
    expect(gameLabel('Demo', 'ios')).toBe('Demo · iOS');
    expect(gameLabel('Across games', '')).toBe('Across games');
  });

  it('describes tied readings without naming an arbitrary winner', () => {
    const other = { ...read, what: 'get_overview' };
    expect(usageFindings({ ...empty, slowest: [read, other], failing: [read, other] })).toEqual([
      'No usage recorded.',
      'Several reads tied for the slowest response times.',
      'Several reads tied for most failures.',
    ]);
  });

  it('displays only failure kinds that actually occurred', () => {
    expect(visibleOutcomes([read]).map(({ key }) => key)).toEqual(['too_many']);
    expect(visibleOutcomes([])).toEqual([]);
  });
});
