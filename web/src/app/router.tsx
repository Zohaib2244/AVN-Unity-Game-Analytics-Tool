// Routes (TanStack Router, code-based). Filters, ranges and views live in search params where a page
// supports "copy link to this view"; everything else is remembered per game in localStorage.
import { Outlet, createRootRoute, createRoute, createRouter, redirect } from '@tanstack/react-router';
import { Shell } from './Shell';
import { GameSection } from './GameSection';
import { HomePage } from '@/pages/Home';
import { NotFoundPage } from '@/pages/NotFound';
import { NewGamePage, pageAt } from './workspacePages';
import { LEGACY_PAGES } from '@/lib/games';
import { PageError } from '@/components/feedback';

export type Search = Record<string, string>;
const search = (raw: Record<string, unknown>): Search => Object.fromEntries(Object.entries(raw).filter(([, value]) => value != null).map(([key, value]) => [key, String(value)]));

const rootRoute = createRootRoute({ component: () => <Shell><Outlet /></Shell>, notFoundComponent: NotFoundPage, validateSearch: search });
const home = createRoute({ getParentRoute: () => rootRoute, path: '/', component: HomePage });
const games = createRoute({ getParentRoute: () => rootRoute, path: '/games', component: HomePage });
const newGame = createRoute({ getParentRoute: () => rootRoute, path: '/games/new', component: NewGamePage, validateSearch: search });
const gameHome = createRoute({ getParentRoute: () => rootRoute, path: '/games/$gameId', component: GameSection, validateSearch: search });
const gameSection = createRoute({ getParentRoute: () => rootRoute, path: '/games/$gameId/$section', component: GameSection, validateSearch: search });
const team = createRoute({ getParentRoute: () => rootRoute, path: '/team', component: pageAt('/team').Page });
const requests = createRoute({ getParentRoute: () => rootRoute, path: '/requests', component: pageAt('/requests').Page, validateSearch: search });
const agentAccess = createRoute({ getParentRoute: () => rootRoute, path: '/agent-access', component: pageAt('/agent-access').Page });
const workspaces = createRoute({ getParentRoute: () => rootRoute, path: '/workspaces', component: pageAt('/workspaces').Page });
const status = createRoute({ getParentRoute: () => rootRoute, path: '/status', component: pageAt('/status').Page, validateSearch: search });
const usage = createRoute({ getParentRoute: () => rootRoute, path: '/usage', component: pageAt('/usage').Page, validateSearch: search });
const experimental = createRoute({ getParentRoute: () => rootRoute, path: '/experimental', component: pageAt('/experimental').Page });
const settings = createRoute({ getParentRoute: () => rootRoute, path: '/settings', component: pageAt('/settings').Page });
// Old workspace-level pages open inside the game now (/keys?game=… lands on its settings, where the key is); the redirect is finished in GameSection
// once the games are known, so here they only keep their query.
const legacy = LEGACY_PAGES.map((path) => createRoute({ getParentRoute: () => rootRoute, path, validateSearch: search, beforeLoad: ({ search: query }) => { throw redirect({ to: '/games/$gameId/$section', params: { gameId: query.game || '-', section: path === '/keys' ? 'settings' : path.slice(1) }, search: Object.fromEntries(Object.entries(query).filter(([key]) => key !== 'game')) }); } }));

const routeTree = rootRoute.addChildren([home, games, newGame, gameHome, gameSection, team, requests, agentAccess, workspaces, status, usage, experimental, settings, ...legacy]);
// A page that fails to draw says so inside the shell, so the sidebar and the rest of the app keep working.
export const router = createRouter({ routeTree, defaultPreload: 'intent', scrollRestoration: true, defaultErrorComponent: PageError });
declare module '@tanstack/react-router' { interface Register { router: typeof router } }
