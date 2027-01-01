import type { AudienceList, ConfigOverview, ExperimentDetail, ExperimentList, MetricResult, QueuePlan } from '../src/pages/experiments/types';

const daysAgo = (days: number) => new Date(Date.now() - days * 86_400_000).toISOString();
const at = daysAgo(0);
const game = { id: 'demo', name: 'Orchard Trails', platform: 'android', bundle_id: '', workspace_id: 'work', created_at: at, features: { remote_config: true } };
const metrics: Record<string, MetricResult> = {
  retention_d1: {
    words: 'Day 1 retention', kind: 'rate', higher_is_better: true, values: { A: 0.34, B: 0.39 },
    players: { A: 3200, B: 3200 }, capped_at: {},
    vs_control: { B: { control: 0.34, variant: 0.39, difference: 0.05, low: 0.027, high: 0.073, relative: 0.147, chance_better: 0.99, expected_loss: 0.00005, standard_error: 0.012 } },
  },
};
const running: ExperimentDetail = {
  id: 'running', name: 'Shorter tutorial', status: 'running', hypothesis: 'Shorter tutorials help more players return.',
  audience_id: null, share_percent: 50,
  variants: [{ id: 'A', name: 'Current values', values: {} }, { id: 'B', name: 'Short tutorial', values: { tutorial_steps: 4 } }],
  goal: 'retention_d1', guardrails: [{ metric: 'bad_exit_rate', max_drop: 0.1 }], enrol: 'new', kind: 'ab',
  min_days: 7, max_days: 42, remove_when_protected: true, use_learnings: false,
  created_by: 'Demo lead', via: 'human', created_at: daysAgo(12), updated_at: at, started_at: daysAgo(4), started_by: 'Demo lead',
  ended_at: null, ended_by: null, end_reason: null, decision: null, ramp_until: null, weights: null,
  results: { available: true, players: 6400, by_variant: { A: 3200, B: 3200 }, metrics, state: 'collecting', summary: 'Short tutorial is ahead so far.', computed_at: at },
  alerts: [], queue: null,
};
const finished: ExperimentDetail = {
  ...running, id: 'finished', name: 'A faster first quest', status: 'ended', started_at: daysAgo(10), ended_at: at, end_reason: 'stopped',
  results: { ...running.results!, state: 'winner', recommended: 'B' },
};
const safety: ExperimentDetail = {
  ...finished, id: 'safety', name: 'Fewer starter hints', end_reason: 'safety',
  alerts: [{ id: 1, experiment_id: 'safety', kind: 'safety', message: 'Stopped by a safety check: Short tutorial was clearly worse on bad exits. Every player is back on the control values.', at, seen: 1 }],
};
const waiting: ExperimentDetail = { ...running, id: 'waiting', name: 'Longer gap between ads', status: 'draft', share_percent: 100, started_at: null, started_by: null, results: null };
const queued: ExperimentDetail[] = [
  { ...waiting, id: 'queue-1', name: 'Rewarded ad after a lost level', goal: 'ads_per_day', queue: { position: 1, reason: null, on: true, config_paused: false } },
  { ...waiting, id: 'queue-2', name: 'Shorter tutorial, second try with three steps', via: 'ai', queue: { position: 2, reason: 'After “Shorter tutorial” has ended and is decided: same variable.', on: true, config_paused: false } },
  { ...waiting, id: 'queue-3', name: 'Double coins on day one', goal: 'retention_d7', queue: { position: 3, reason: null, on: true, config_paused: false } },
];
const queuePlan: QueuePlan = { items: [
  { id: 'queue-1', days: 14, most: false, starts_in: { days: 10, most: false }, after: null },
  { id: 'queue-2', days: 12, most: false, starts_in: null, after: null },
  { id: 'queue-3', days: 42, most: true, starts_in: { days: 24, most: false }, after: null },
] };
const experiments = [running, finished, safety, waiting, ...queued];
const config: ConfigOverview = {
  variables: Array.from({ length: 12 }, (_, index) => ({
    key: index ? `orchard_upgrade_${index}` : 'tutorial_steps', type: 'int', default: 7, min: 1, max: 12 + index, allowed: null,
    live: true, description: '', source: 'manual', created_at: at, updated_at: at, archived_at: null,
  })),
  overrides: [], published_version: 1, unpublished: [], builds: [], requests: [],
  settings: { holdout_percent: 5, kill: false, ai_mode: 'advise', agent_runs_per_day: 1, refresh_seconds: 3600, protect_payers: true, protect_new_paid_days: 0, protect_countries: [], ramp_percent: 10, tests_at_once: 1, queue_on: true },
};

export function abTestsFixture(path: string): unknown {
  const empty = path.includes('/empty/');
  const off = path.includes('/off/');
  const audienceList: AudienceList = {
    audiences: empty ? [] : [{
      id: 'buyers', name: 'Players who buy', description: 'Everyone who has bought something.', rules: { payer: true },
      protected: false, created_by: 'system', via: 'system', created_at: at, updated_at: at,
      behaviour: true, members: 418, used_by_overrides: false, used_by_tests: [],
    }, ...Array.from({ length: 12 }, (_, index) => ({
      id: `group-${index}`, name: index ? `Orchard players · group ${index}` : 'New Android players',
      description: '', rules: { platforms: [index % 2 ? 'ios' : 'android'], days_since_install: { max: 7 + index } },
      protected: false, created_by: 'Demo lead', via: 'human', created_at: at, updated_at: at,
      behaviour: true, members: 4200 - index * 97, used_by_overrides: false, used_by_tests: [],
    }))],
    protected: { players: 418, computed_at: at },
  };
  if (path === '/v1/me') return { is_admin: true, can_manage_team: true, name: 'Demo lead', email: '', source: 'local', workspaces: [{ id: 'work', name: 'Studio', role: 'admin' }] };
  if (path === '/v1/overview') return { games: [game, { ...game, id: 'empty', name: 'Quiet Orchard' }, { ...game, id: 'off', name: 'Hidden Meadow', features: { remote_config: false } }] };
  if (off) return undefined;
  const endpoint = path.split('/').slice(4).join('/');
  switch (endpoint) {
    case 'remote-config': return config;
    case 'audiences': return audienceList;
    case 'audiences/preview': return { available: true, players_30d: 4200, players_7d: 1000, new_per_day: 140, payers: 80, of_players_30d: 12000, unchecked: [], note: '' };
    case 'experiments': return { experiments: empty ? [] : experiments.map((test) => ({ ...test, players: test.results?.players, summary: test.results?.summary, state: test.results?.state })), alerts: [], queue: { on: true, config_paused: false, at_once: 1, items: empty ? [] : queued.map((test) => ({ id: test.id, added_by: 'Demo lead', added_at: at, reason: test.queue!.reason })) } } satisfies ExperimentList;
    case 'experiments/queue/plan': return queuePlan;
    case 'experiments/plan': return { available: false, reason: 'Collect more player data to estimate the duration.' };
    case 'experiments/waiting/room': return { fits: false, same_variable: null, tests: [
      { id: 'running', name: 'Shorter tutorial', status: 'running', share_percent: 100, split_percent: 50, days: 14, split_days: 28, max_days: 42, split_too_long: false },
      { id: 'waiting', name: 'Longer gap between ads', status: 'draft', share_percent: 100, split_percent: 50, days: 24, split_days: 47, max_days: 42, split_too_long: true },
    ] };
    case 'experiment-inbox': return { proposals: [], variable_requests: [] };
    case 'experiment-goals':
    case 'learnings': return [];
    case 'game-profile': return { profile: null };
    case 'planner-runs': return { enabled: true, runs: [] };
    case 'insights/catalog': return { events: [] };
    default: return experiments.find((test) => endpoint === `experiments/${test.id}`);
  }
}
