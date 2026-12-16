import { platformLabel } from '@/lib/format';

export type Surface = 'page' | 'background' | 'nutbot' | 'mcp' | 'export';
export type Outcome = 'timeout' | 'too_many' | 'error';
type Counts = { count: number; total_ms: number };
type Task = { surface: Surface; what: string };
export type UsageRead = Task & Counts & {
  game_id: string;
  game: string;
  platform: string;
  p95_ms?: number;
  daily_p95_ms?: number;
  failures?: Partial<Record<Outcome, number>>;
  facts?: number;
  raw?: number;
};
export type UsageReport = {
  days: number;
  keep_days: number;
  /** `background`: reads the website repeated by itself (polling), left out of every other count. */
  totals: { count: number; failed: number; background?: number };
  by_game: (Counts & { game_id: string; name: string; platform: string })[];
  by_surface: (Counts & { surface: Surface })[];
  by_what: (Counts & Task)[];
  actors: (Task & { actor: string; count: number })[];
  slowest: UsageRead[];
  failing: UsageRead[];
  reads_events: UsageRead[];
};

export const surfaceLabel: Record<Surface, string> = {
  page: 'Pages', background: 'Automatic refresh', nutbot: 'NutBot', mcp: 'MCP', export: 'Exports',
};

/** "Puzzle Panda · Android"; "Across games" and removed games have no platform. */
export const gameLabel = (name: string, platform: string): string => platform ? `${name} · ${platformLabel(platform)}` : name;

/** Every route the usage log records (usage.surface_of), named after the page or panel that reads it.
 * tests/test_usage.py checks that each recorded route has a name here. */
export const routeNames: Record<string, string> = {
  '/v1/me': 'Account',
  '/v1/overview': 'Games · Totals',
  '/v1/games': 'Games list',
  '/v1/workspaces': 'Workspaces',
  '/v1/team': 'Team',
  '/v1/audit': 'Team · Audit log',
  '/v1/mcp-keys': 'Agent access · Keys',
  '/v1/connect': 'Requests',
  '/v1/connect/token': 'Requests · Connect token',
  '/v1/connect/requests/{request_id}/icon': 'Requests · Icon',
  '/v1/db-health': 'Server status · Databases',
  '/v1/admin/analytics-worker': 'Settings · Analytics worker',
  '/v1/sdk': 'Settings · SDK',
  '/v1/sdk/download': 'Settings · SDK download',
  '/v1/nutbot': 'NutBot · Settings',
  '/v1/nutbot/limits': 'NutBot · Limits',
  '/v1/experimental': 'Experimental features',
  '/v1/games/{game_id}/history': 'History',
  '/v1/games/{game_id}/about': 'About the game',
  '/v1/games/{game_id}/next-build': 'Next build list',
  '/v1/games/{game_id}/next-build/{item_id}': 'Next build list',
  '/v1/nutbot/usage': 'NutBot · Usage',
  '/v1/nutbot/skills': 'NutBot · Skills',
  '/v1/workspaces/{workspace_id}/analytics-thresholds': 'Settings · Analytics thresholds',
  '/v1/workspaces/{workspace_id}/standard': 'Settings · Events standard',
  '/v1/workspaces/{workspace_id}/standard/download': 'Settings · Events standard download',
  '/v1/games/{game_id}': 'Game settings',
  '/v1/games/{game_id}/remote-config': 'Config',
  '/v1/games/{game_id}/remote-config/versions': 'Config · Versions',
  '/v1/games/{game_id}/remote-config/audit': 'Config · Changes',
  '/v1/games/{game_id}/remote-config/health': 'Config · Delivery',
  '/v1/games/{game_id}/remote-config/stats': 'Config · Fetch stats',
  '/v1/games/{game_id}/audiences': 'Audiences',
  '/v1/games/{game_id}/audiences/preview': 'Audiences · Preview',
  '/v1/games/{game_id}/experiments': 'Tests',
  '/v1/games/{game_id}/experiments/{experiment_id}': 'Tests · Results',
  '/v1/games/{game_id}/experiments/plan': 'Tests · Plan',
  '/v1/games/{game_id}/experiments/queue/plan': 'Tests · Queue',
  '/v1/games/{game_id}/experiments/{experiment_id}/room': 'Tests · Split',
  '/v1/games/{game_id}/experiment-goals': 'Tests · Goals',
  '/v1/games/{game_id}/experiment-inbox': 'Tests · Inbox',
  '/v1/games/{game_id}/game-profile': 'Tests · Game profile',
  '/v1/games/{game_id}/learnings': 'Tests · Learnings',
  '/v1/games/{game_id}/learnings/estimate': 'Tests · Estimate',
  '/v1/games/{game_id}/planner-runs': 'Tests · Planner runs',
  '/v1/games/{game_id}/access': 'Game settings · Access',
  '/v1/games/{game_id}/key': 'Game settings · API key',
  '/v1/games/{game_id}/key/replace': 'Game settings · Replace API key',
  '/v1/games/{game_id}/icon': 'Game icon',
  '/v1/games/{game_id}/environment-fixes': 'Game settings · Environment fixes',
  '/v1/games/{game_id}/cost-settings': 'Game settings · Campaign costs',
  '/v1/games/{game_id}/versions': 'Version data',
  '/v1/games/{game_id}/health': 'Game health',
  '/v1/health/live': 'Live state across games',
  '/v1/games/{game_id}/health/live': 'Live state',
  '/v1/games/{game_id}/events/live': 'Live events',
  '/v1/games/{game_id}/export': 'Exports · Game export',
  '/v1/games/{game_id}/standard': 'Event setup · Events standard',
  '/v1/games/{game_id}/dictionary': 'Event setup',
  '/v1/games/{game_id}/dictionary/imports': 'Event setup · Imports',
  '/v1/games/{game_id}/dictionary/drafts': 'Event setup · Drafts',
  '/v1/games/{game_id}/dictionary/discovery': 'Event setup · Discovery',
  '/v1/games/{game_id}/mappings': 'Event setup · Level mappings',
  '/v1/games/{game_id}/mappings/status': 'Event setup · Mapping status',
  '/v1/games/{game_id}/insights/processing': 'Settings · Processing',
  '/v1/games/{game_id}/insights/facets': 'Filter menus',
  '/v1/games/{game_id}/insights/catalog': 'Event and parameter lists',
  '/v1/games/{game_id}/insights/summary': 'Overview',
  '/v1/games/{game_id}/insights/sessions': 'Sessions',
  '/v1/games/{game_id}/insights/retention': 'Retention',
  '/v1/games/{game_id}/insights/performance': 'Performance',
  '/v1/games/{game_id}/insights/acquisition': 'Acquisition',
  '/v1/games/{game_id}/insights/acquisition/cohorts': 'Acquisition · Cohorts',
  '/v1/games/{game_id}/insights/ads/revenue': 'Ads · Revenue',
  '/v1/games/{game_id}/insights/ads/states': 'Ads · Serving',
  '/v1/games/{game_id}/insights/ads/failures': 'Ads · Failures',
  '/v1/games/{game_id}/insights/ads/failure': 'Ads · One failure',
  '/v1/games/{game_id}/insights/ads/delivery': 'Ads · Delivery',
  '/v1/games/{game_id}/insights/ads/placements': 'Ads · Placements',
  '/v1/games/{game_id}/insights/ads/creatives': 'Ads · Creatives',
  '/v1/games/{game_id}/insights/funnel': 'Funnels · Result',
  '/v1/games/{game_id}/insights/funnels': 'Funnels · Saved',
  '/v1/games/{game_id}/insights/journeys': 'Journeys',
  '/v1/games/{game_id}/insights/journeys/players': 'Journeys · Players',
  '/v1/games/{game_id}/insights/events': 'Events',
  '/v1/games/{game_id}/insights/events/activity': 'Events · Activity',
  '/v1/games/{game_id}/insights/events/detail': 'Events · Detail',
  '/v1/games/{game_id}/insights/levels': 'Levels',
  '/v1/games/{game_id}/insights/levels/difficulty': 'Levels · Difficulty',
  '/v1/games/{game_id}/insights/levels/features': 'Levels · Features',
  '/v1/games/{game_id}/insights/levels/players': 'Levels · Players',
  '/v1/games/{game_id}/insights/player-groups': 'Levels · Group comparison',
  '/v1/games/{game_id}/insights/group-library': 'Saved groups',
  '/v1/games/{game_id}/insights/players': 'Players',
  '/v1/games/{game_id}/insights/player-chip-options': 'Players · Group options',
  '/v1/games/{game_id}/insights/player-group-counts': 'Players · Group counts',
  '/v1/games/{game_id}/insights/player-summary': 'Player · Summary',
  '/v1/games/{game_id}/insights/story': 'Player · Story',
  '/v1/games/{game_id}/insights/journey': 'Player · Raw events',
  '/v1/games/{game_id}/insights/device-specs': 'Player · Device',
  '/v1/games/{game_id}/insights/highlights': 'Player · Highlights',
  '/v1/games/{game_id}/nutbot/chats': 'NutBot · Chats',
  '/v1/games/{game_id}/nutbot/chats/{chat_id}': 'NutBot · Chat',
  '/v1/games/{game_id}/nutbot/chats/{chat_id}/trace': 'NutBot · Chat trace',
  '/v1/games/{game_id}/nutbot/reports': 'NutBot · Reports',
  '/v1/games/{game_id}/nutbot/reports/{report_id}': 'NutBot · Report',
  '/mcp': 'MCP request',
  '/mcp/{url_secret}': 'MCP request',
};

/** NutBot and MCP tools are named from their slug ("get_ad_revenue" → "Ad revenue"), except these. */
const toolNames: Record<string, string> = { get_ltv: 'Lifetime value', get_context: 'Game context' };

export function taskLabel(what: string): string {
  if (routeNames[what]) return routeNames[what];
  if (toolNames[what]) return toolNames[what];
  const words = what.startsWith('/')
    ? what.replace(/^\/v1\//, '').replace(/^games\/\{game_id\}\/(insights\/)?/, '')
      .split('/').filter((part) => !part.startsWith('{')).join(' · ')
    : what.replace(/^get_/, '');
  return words.replace(/[-_]/g, ' ').replace(/^./, (letter) => letter.toUpperCase());
}

/** The plain-words answer above the tabs. On Speed or Failures, that tab's own sentence is left out:
 * the first row of its table already says it. */
export function usageFindings(report: UsageReport, view: 'activity' | 'speed' | 'failures' | 'sources' = 'activity'): string[] {
  const actor = report.actors[0];
  const most = report.by_what[0];
  const slow = report.slowest[0];
  const failed = report.failing[0];
  const tiedSpeed = slow && report.slowest[1] && latency(slow) === latency(report.slowest[1]);
  const tiedFailures = failed && report.failing[1] && failureCount(failed) === failureCount(report.failing[1]);
  return [
    actor ? `${actor.actor} uses ${taskLabel(actor.what)} most.`
      : most ? `${taskLabel(most.what)} was used most.` : 'No usage recorded.',
    ...(slow && view !== 'speed' ? [tiedSpeed ? 'Several reads tied for the slowest response times.'
      : `${taskLabel(slow.what)} had the slowest response times.`] : []),
    ...(view === 'failures' ? [] : failed ? [tiedFailures ? 'Several reads tied for most failures.'
      : `${taskLabel(failed.what)} failed most often.`] : ['No failed reads.']),
  ];
}

/** The ranges Usage offers: never past the days that keep accounts and keys (`keep_days`). */
export function dayRanges(keepDays: number): number[] {
  return [...new Set([7, 30, 90, keepDays])].filter((days) => days >= 1 && days <= keepDays).sort((a, b) => a - b);
}

const latency = (row: UsageRead) => Math.max(row.p95_ms ?? -1, row.daily_p95_ms ?? -1);
const failureCount = (row: UsageRead) => Object.values(row.failures ?? {}).reduce((sum, count) => sum + count, 0);

export const outcomeColumns: { key: Outcome; label: string }[] = [
  { key: 'timeout', label: 'Timeouts' },
  { key: 'too_many', label: 'Limits' },
  { key: 'error', label: 'Errors' },
];

export function visibleOutcomes(rows: UsageRead[]) {
  return outcomeColumns.filter(({ key }) => rows.some((row) => row.failures?.[key]));
}
