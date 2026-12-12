// The workspace pages (Team, Agent access, Server status, Usage, Settings, Workspaces): one list for the
// routes, the account menu, the workspace sidebar, the command palette and the sheet over a game page.
import { Suspense, lazy, type ComponentType, type ReactElement } from 'react';
import type { IconName } from '@avn/ui';
import { Skeleton } from '@/components/feedback';

// Fetched when first opened (Home and the shell come with the first load).
const later = (load: () => Promise<Record<string, unknown>>, name: string) => {
  const Page = lazy(async () => ({ default: (await load())[name] as ComponentType }));
  return function Later(): ReactElement { return <Suspense fallback={<Skeleton kind="stats" />}><Page /></Suspense>; };
};

export type WorkspacePage = {
  /** The `panel` value when the page opens over a game page. */
  id: string;
  path: '/team' | '/requests' | '/agent-access' | '/status' | '/usage' | '/settings' | '/workspaces' | '/experimental';
  label: string;
  icon: IconName;
  /** Only for people who manage the team (the admin). */
  admin: boolean;
  Page: () => ReactElement;
};

export const NewGamePage = later(() => import('@/pages/NewGame'), 'NewGamePage');

/** In the order the workspace sidebar lists them. */
export const WORKSPACE_PAGES: WorkspacePage[] = [
  { id: 'team', path: '/team', label: 'Team', icon: 'team', admin: true, Page: later(() => import('@/pages/Team'), 'TeamPage') },
  { id: 'requests', path: '/requests', label: 'Requests', icon: 'bell', admin: true, Page: later(() => import('@/pages/Requests'), 'RequestsPage') },
  { id: 'agent-access', path: '/agent-access', label: 'Agent access', icon: 'key', admin: true, Page: later(() => import('@/pages/AgentAccess'), 'AgentAccessPage') },
  { id: 'status', path: '/status', label: 'Server status', icon: 'pulse', admin: false, Page: later(() => import('@/pages/Status'), 'StatusPage') },
  { id: 'usage', path: '/usage', label: 'Usage', icon: 'checklist', admin: true, Page: later(() => import('@/pages/Usage'), 'UsagePage') },
  { id: 'experimental', path: '/experimental', label: 'Experimental', icon: 'spark', admin: true, Page: later(() => import('@/pages/Experimental'), 'ExperimentalPage') },
  { id: 'settings', path: '/settings', label: 'Settings', icon: 'sliders', admin: false, Page: later(() => import('@/pages/Settings'), 'SettingsPage') },
  { id: 'workspaces', path: '/workspaces', label: 'Workspaces', icon: 'building', admin: true, Page: later(() => import('@/pages/Team'), 'WorkspacesPage') },
];

export const pageAt = (path: string): WorkspacePage => WORKSPACE_PAGES.find((page) => page.path === path)!;

/** The workspace pages this person may open, in sidebar order. */
export const workspacePagesFor = (canManageTeam: boolean): WorkspacePage[] => WORKSPACE_PAGES.filter((page) => canManageTeam || !page.admin);
