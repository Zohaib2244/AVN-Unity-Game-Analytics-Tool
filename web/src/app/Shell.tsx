// App shell (avn-ux shell.md): grouped sidebar with one sliding highlight, top bar, account menu,
// command palette (Ctrl/Cmd + K), tablet rail and phone tab bar, refresh and auto-refresh, the bell,
// copy link, theme switch, shortcuts (Ctrl /), offline banner, request activity.
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type MouseEvent as ReactMouseEvent, type ReactElement, type ReactNode } from 'react';
import { Link, useNavigate, useRouterState } from '@tanstack/react-router';
import { IngestMeter } from './IngestMeter';
import { AccountMenu, AppShell, BellButton, CommandPalette, IconButton, MoreSheet, Page, Popover, SearchButton, ShortcutsDialog, Sidebar, SidebarNav, SingleSelect, TabBar, TopBar, Workspace, type CommandItem, type IconName, type NavGroup } from '@avn/ui';
import { freshness, refreshAll, requestActivity } from '@/api';
import { GAME_SECTIONS, PLATFORM_ORDER, ROLE_LABELS, gameGroups, gamePath, iconURL, initials, sameGame, withIcon } from '@/lib/games';
import { platformLabel, relativeTime } from '@/lib/format';
import { copyText, useStored } from '@/lib/store';
import { NotificationHistory, TransientToast, useNotify } from '@/components/feedback';
import { BrandMark } from '@/components/BrandMark';
import { Ico } from '@/components/icons';
import { useSession } from './session';
import { useCurrentGame } from './GameSection';
import { useNutBot } from './nutbot';
import { NutBotHost } from '@/pages/nutbot/NutBot';
import { useTheme } from './theme';
import { GameSwitcher, variantFor } from './GameSwitcher';
import { useBrowserPage } from './browserPage';
import { WorkspaceSheet } from './WorkspaceSheet';
import { workspacePagesFor } from './workspacePages';

const NAV_GROUPS: NavGroup[] = [
  { label: 'Analyze', items: GAME_SECTIONS.slice(0, 9).map(([id, icon, label]) => ({ id, icon: icon as IconName, label })) },
  { label: 'Data', items: GAME_SECTIONS.slice(9, 13).map(([id, icon, label]) => ({ id, icon: icon as IconName, label })) },
  { label: 'Tune', collapsible: true, defaultClosed: true, items: GAME_SECTIONS.slice(13, 16).map(([id, icon, label]) => ({ id, icon: icon as IconName, label })) },
  { label: 'Manage', collapsible: true, defaultClosed: true, items: GAME_SECTIONS.slice(16).map(([id, icon, label]) => ({ id, icon: icon as IconName, label })) },
];
const PHONE_TABS = ['overview', 'levels', 'players', 'sessions'];
const AUTO_KEY = 'avn-auto-refresh';

function useActivity(): boolean {
  const pending = useSyncExternalStore(requestActivity.subscribe, requestActivity.get, requestActivity.get);
  const [shown, setShown] = useState(false);
  useEffect(() => { if (!pending) { setShown(false); return; } const timer = setTimeout(() => setShown(true), 250); return () => clearTimeout(timer); }, [pending]);
  return shown;
}

function accountMenuKey(event: KeyboardEvent): void {
  if (!(event.target instanceof HTMLElement)) return;
  const account = event.target.closest('.acct');
  const trigger = account?.querySelector<HTMLButtonElement>('.acct-btn');
  if (!account || !trigger) return;
  const items = () => [...account.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')];
  const { key } = event;
  const arrow = key === 'ArrowUp' || key === 'ArrowDown';
  if (event.target === trigger) {
    const open = trigger.getAttribute('aria-expanded') === 'true';
    if (arrow || (!open && (key === 'Enter' || key === ' '))) {
      event.preventDefault();
      if (!open) trigger.click();
      requestAnimationFrame(() => items().at(key === 'ArrowUp' ? -1 : 0)?.focus());
    }
    return;
  }
  const options = items();
  const index = options.indexOf(event.target as HTMLButtonElement);
  if (index < 0) return;
  if (key === 'Escape') trigger.focus();
  if (arrow || key === 'Home' || key === 'End') {
    event.preventDefault();
    const next = key === 'Home' ? 0 : key === 'End' ? options.length - 1
      : (index + (key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
    options[next]?.focus();
  }
}

export function Shell({ children }: { children: ReactNode }): ReactElement {
  const { me, overview, workspace, chooseWorkspace, role, canManageGames, variantsOf } = useSession();
  const { game, section } = useCurrentGame();
  const navigate = useNavigate();
  const pathname = useRouterState({ select: (state) => state.location.pathname });
  const href = useRouterState({ select: (state) => state.location.href });
  const search = useRouterState({ select: (state) => state.location.search }) as Record<string, string | undefined>;
  const gameIds = useMemo(() => overview.games.map((item) => item.id), [overview.games]);
  useBrowserPage(href, workspace, me.email || me.source, gameIds);
  const { toast } = useNotify();
  const { theme, density, toggleTheme } = useTheme();
  const nutbot = useNutBot();
  const busy = useActivity();
  const [palette, setPalette] = useState(false);
  const [shortcuts, setShortcuts] = useState(false);
  const [sheet, setSheet] = useState(false);
  const [bell, setBell] = useState(false);
  const [copiedLink, setCopiedLink] = useState(0);
  const [switcher, setSwitcher] = useState(false);
  const [refreshMenu, setRefreshMenu] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [online, setOnline] = useState(() => navigator.onLine);
  const [auto, setAuto] = useState<number>(() => Number(localStorage.getItem(AUTO_KEY) || 0));
  const bellButton = useRef<HTMLButtonElement>(null);
  const refreshButton = useRef<HTMLButtonElement>(null);
  const refreshMenuButton = useRef<HTMLButtonElement>(null);
  const switchAnchor = useRef<HTMLElement | null>(null);
  const openSwitcher = useCallback((from?: HTMLElement | null) => {
    switchAnchor.current = from ?? document.querySelector<HTMLElement>('.crumbs > span:nth-child(2) > .crumb-link') ?? document.querySelector<HTMLElement>('.game-switch, .m-switch');
    setSwitcher(true);
  }, []);
  const updated = useSyncExternalStore(freshness.subscribe, freshness.get, freshness.get);

  const refresh = useCallback(async () => { setRefreshing(true); try { await refreshAll(); } finally { setRefreshing(false); } }, []);
  const setAutoRefresh = useCallback((minutes: number, announce = true) => {
    setAuto(minutes);
    try { localStorage.setItem(AUTO_KEY, String(minutes)); } catch { /* storage unavailable */ }
    if (announce) toast(minutes ? `Auto-refresh every ${minutes} min` : 'Auto-refresh off', null, 'info', minutes ? 'The page refreshes while this tab is open.' : '');
  }, [toast]);
  useEffect(() => { if (!auto) return; const timer = setInterval(() => { if (!document.hidden) void refresh(); }, auto * 60000); return () => clearInterval(timer); }, [auto, refresh]);
  useEffect(() => {
    const off = () => setOnline(false);
    const on = () => { setOnline(true); void refresh(); toast('Back online', null, 'info', 'The page is refreshing.'); };
    window.addEventListener('offline', off); window.addEventListener('online', on);
    return () => { window.removeEventListener('offline', off); window.removeEventListener('online', on); };
  }, [refresh, toast]);

  const copyLink = useCallback(async () => {
    if (await copyText(location.href)) setCopiedLink((previous) => previous + 1);
    else toast('Copy failed: your browser blocked clipboard access.');
  }, [toast]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && sheet) {
        event.preventDefault();
        setSheet(false);
        return;
      }
      accountMenuKey(event);
      const mod = event.ctrlKey || event.metaKey;
      if (mod && event.key.toLowerCase() === 'k') { event.preventDefault(); setPalette(true); }
      else if (mod && event.key === '/') { event.preventDefault(); setShortcuts(true); }
      else if (mod && event.key.toLowerCase() === 'j') { event.preventDefault(); if (nutbot.usable) nutbot.toggle(); }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [nutbot, sheet]);

  const title = game ? (GAME_SECTIONS.find(([key]) => key === section)?.[2] ?? 'Overview') : ({ '/': 'Games', '/games': 'Games', '/games/new': 'Register game', '/team': 'Team', '/agent-access': 'Agent access', '/workspaces': 'Workspaces', '/status': 'Server status', '/usage': 'Usage', '/ai-agents': 'AI agents', '/experimental': 'Experimental', '/settings': 'Settings' } as Record<string, string>)[pathname] || 'AVN Analytics';
  useEffect(() => { document.title = `${game ? `${title} · ${game.name}` : title} · AVN Analytics`; }, [title, game]);

  // One list of workspace pages, filtered by what this person may open: the sidebar lists them in its
  // order, the account menu keeps Workspaces first and adds the theme switch.
  const pages = useMemo(() => workspacePagesFor(!!me.can_manage_team), [me.can_manage_team]);
  // Config, Audiences and Tests only for games an admin switched Remote Config on for.
  const tuneOn = !!game?.features?.remote_config;
  const navGroups = useMemo(() => (tuneOn ? NAV_GROUPS : NAV_GROUPS.filter((group) => group.label !== 'Tune')), [tuneOn]);
  const accountItems = useMemo(() => [
    ...pages.filter((page) => page.id === 'workspaces'), ...pages.filter((page) => page.id !== 'workspaces'),
  ].map(({ path, label, icon }) => ({ id: path as string, label, icon })).concat({ id: 'theme', label: 'Light or dark theme', icon: 'eye' }), [pages]);
  // Inside a game a workspace page opens over the game page, so a small change doesn't lose your place.
  const panel = game ? pages.find((page) => page.id === search.panel) ?? null : null;
  const panelOpenedHere = useRef(false);
  useEffect(() => { if (!panel) panelOpenedHere.current = false; }, [panel]);
  const openPage = useCallback((path: string) => {
    const page = pages.find((item) => item.path === path);
    if (!game || !page) { void navigate({ to: path }); return; }
    panelOpenedHere.current = true;
    void navigate({ to: pathname, search: (previous: Record<string, string | undefined>) => ({ ...previous, panel: page.id }), resetScroll: false });
  }, [game, pages, navigate, pathname]);
  const closePanel = useCallback(() => {
    // Opened from here: going back closes it, so Back after that doesn't open it again. Opened from a link: drop it.
    if (panelOpenedHere.current) { panelOpenedHere.current = false; window.history.back(); return; }
    void navigate({ to: pathname, search: (previous: Record<string, string | undefined>) => { const { panel: _panel, ...rest } = previous; return rest; }, replace: true, resetScroll: false });
  }, [navigate, pathname]);
  const onAccount = (id: string) => (id === 'theme' ? toggleTheme() : openPage(id));
  const commands = useMemo<CommandItem[]>(() => [
    ...(game ? navGroups.flatMap((group) => group.items.map((item) => ({ id: `page:${item.id}`, group: 'Pages', label: item.label, icon: item.icon, hint: game.name, run: () => navigate({ to: gamePath(game, item.id) }) }))) : []),
    { id: 'page:games', group: 'Pages', label: 'All games', icon: 'grid', run: () => navigate({ to: '/' }) },
    ...accountItems.filter((item) => item.id !== 'theme').map((item) => ({ id: `page:${item.id}`, group: 'Pages', label: item.label, icon: item.icon, run: () => openPage(item.id) })),
    ...gameGroups(overview.games).map((group) => ({ id: `game:${group.primary.id}`, group: 'Games', label: group.name, icon: 'pad' as IconName, hint: game && sameGame(group.primary, game) ? 'this game' : group.primary.bundle_id, run: () => navigate({ to: gamePath(variantFor(group, game?.platform), game ? section : 'overview') }) })),
    { id: 'act:refresh', group: 'Actions', label: 'Refresh data', icon: 'refresh', run: () => void refresh() },
    { id: 'act:link', group: 'Actions', label: 'Copy link to this view', icon: 'link', run: () => void copyLink() },
    { id: 'act:theme', group: 'Actions', label: 'Switch light or dark theme', icon: 'eye', run: toggleTheme },
    ...(nutbot.usable ? [{ id: 'act:nutbot', group: 'Actions', label: 'Ask NutBot', icon: 'bot' as IconName, run: () => nutbot.setOpen(true) }] : []),
  ], [game, navGroups, accountItems, overview.games, navigate, openPage, refresh, copyLink, toggleTheme, nutbot]);

  const accountName = me.name || (me.email || '').split('@')[0] || 'Administrator';
  const variants = game ? variantsOf(game) : [];
  const missing = game && canManageGames ? PLATFORM_ORDER.filter((platform) => !variants.some((item) => item.platform === platform)) : [];
  const mark = game ? withIcon(variants) : null;
  const workspaceNav: NavGroup[] = [{ label: '', items: [{ id: '/', label: 'Games', icon: 'grid' }, ...pages.map(({ path, label, icon }) => ({ id: path as string, label, icon }))] }];
  const navActive = game ? section : ['/', '/games', '/games/new'].includes(pathname) ? '/' : pages.some((page) => page.path === pathname) ? pathname : null;
  const onNav = (id: string) => navigate({ to: game ? gamePath(game, id) : id });
  const navInNewTab = (event: ReactMouseEvent<HTMLDivElement>) => {
    if (!(event.button === 1 || event.metaKey || event.ctrlKey)) return;
    const label = (event.target as Element).closest('button')?.textContent?.trim();
    const item = (game ? navGroups : workspaceNav).flatMap((group) => group.items).find((entry) => entry.label === label);
    if (!item) return;
    event.preventDefault(); event.stopPropagation();
    window.open(game ? gamePath(game, item.id) : item.id, '_blank', 'noopener');
  };
  const labels = Object.fromEntries(NAV_GROUPS.flatMap((group) => group.items.map((item) => [item.id, item])));
  const tabs = game ? PHONE_TABS.map((key) => labels[key]!) : [{ id: '/', label: 'Games', icon: 'grid' as IconName }, ...accountItems.filter((item) => item.id !== '/agent-access').slice(0, 3).map((item) => ({ ...item, label: item.label.replace('Server status', 'Status') }))];
  const sheetSections = [
    ...(game ? navGroups.map((group) => ({ label: group.label, items: group.items.filter((item) => !PHONE_TABS.includes(item.id)) })).filter((group) => group.items.length) : []),
    { label: 'Account', items: accountItems },
  ];

  // The sidebar folds to an icon rail (your choice is kept in this browser); [ does it from the keyboard.
  const [rail, setRail] = useStored<boolean>('avn-sidebar-rail', false);
  const toggleRail = useCallback(() => setRail((previous) => !previous), [setRail]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (event.key !== '[' || event.ctrlKey || event.metaKey || event.altKey || (target && (/^(INPUT|SELECT|TEXTAREA)$/.test(target.tagName) || target.isContentEditable)) || document.querySelector('dialog[open]')) return;
      toggleRail();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [toggleRail]);
  // When the list is taller than the window it scrolls on its own: keep the current page's item in view.
  useEffect(() => {
    const reveal = () => {
      const list = document.querySelector<HTMLElement>('.side .nav');
      const item = list?.querySelector<HTMLElement>('.ni.on');
      if (!list || !item) return;
      const room = list.getBoundingClientRect();
      const box = item.getBoundingClientRect();
      if (box.bottom > room.bottom) list.scrollTop += box.bottom - room.bottom + 8;
      else if (box.top < room.top) list.scrollTop -= room.top - box.top + 8;
    };
    reveal();
    const later = setTimeout(reveal, 400); // a group that opens for this page finishes its slide first
    return () => clearTimeout(later);
  }, [section, game?.id, pathname, rail]);
  // In the rail the labels are hidden: give each icon its name as a tooltip.
  const nameInRail = (event: ReactMouseEvent<HTMLDivElement>) => {
    const item = (event.target as HTMLElement).closest('.ni');
    if (item && !item.getAttribute('title')) item.setAttribute('title', item.querySelector('.lbl')?.textContent || '');
  };

  const sidebar = (
    <Sidebar>
      <div className="side-head">
        <Link to="/" className="brand" title="All games"><span className="mark px-mark" aria-hidden="true"><BrandMark size={28} /></span><span className="brand-t">AVN Analytics</span></Link>
        <button type="button" className="side-toggle" aria-label={rail ? 'Expand the sidebar' : 'Collapse the sidebar'} aria-pressed={rail} title={`${rail ? 'Expand' : 'Collapse'} the sidebar  [`} onClick={toggleRail}><Ico name="chevron" size={14} /></button>
      </div>
      {me.workspaces.length > 1 || me.is_admin ? (
        <div className="ws-switch"><label className="eyebrow" htmlFor="ws-select">Workspace</label>
          <select id="ws-select" value={workspace ?? ''} onChange={(event) => { chooseWorkspace(event.target.value); void navigate({ to: '/' }); }}>{me.workspaces.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></div>
      ) : null}
      {game ? (
        <>
          <button type="button" className="game game-switch" aria-haspopup="listbox" aria-expanded={switcher} aria-label={`Switch game: ${game.name}`} title={`${game.name} · ${game.bundle_id}. Switch game`} onClick={(event) => openSwitcher(event.currentTarget)}><span className="g-ic" aria-hidden="true">{mark ? <img src={iconURL(mark)} alt="" width={30} height={30} /> : initials(game.name)}</span><span className="gm"><b>{game.name}</b><small>{game.bundle_id}</small></span><Ico name="chevron" className="game-switch-arrow" size={14} /></button>
          <div className={`platforms${variants.length + missing.length < 2 ? ' one' : ''}`} role="group" aria-label="Platform">
            {variants.map((item) => <Link key={item.id} to={gamePath(item, section)} className={item.id === game.id ? 'on' : ''} aria-current={item.id === game.id ? 'page' : undefined} title={item.bundle_id}>{platformLabel(item.platform)}{item.archived_at ? ' · paused' : ''}</Link>)}
            {missing.map((platform) => <Link key={platform} className="add" to="/games/new" search={{ name: game.name, bundle_id: game.bundle_id, platform }} title={`Register the ${platformLabel(platform)} version`}>+ {platformLabel(platform)}</Link>)}
          </div>
        </>
      ) : null}
      {/* The shared nav draws buttons, not links: give them what a link does with Ctrl/Cmd-click and middle-click. */}
      <div className="nav-links" onClickCapture={navInNewTab} onAuxClick={navInNewTab} onMouseOver={nameInRail}>
        <SidebarNav key={game ? (tuneOn ? 'tune' : 'plain') : 'workspace'} groups={game ? navGroups : workspaceNav} active={navActive} onSelect={onNav} label={game ? 'Game' : 'Workspace'} />
      </div>
      <AccountMenu name={accountName} role={`${ROLE_LABELS[role] || role}${me.source === 'lan' ? ' · local network' : ''}`} initial={accountName.slice(0, 1).toUpperCase()} items={accountItems} onSelect={onAccount} />
    </Sidebar>
  );
  const crumbs = game
    ? [{ label: 'Games', onClick: () => navigate({ to: '/' }) }, { label: `${game.name} · ${platformLabel(game.platform)}`, onClick: () => openSwitcher() }, { label: title }]
    : [{ label: 'Workspace' }, { label: title }];

  return (
    <>
      {busy ? <div id="request-activity" role="status" aria-label="Loading data"><span /><span className="sr-only">Loading data…</span></div> : null}
      {!online ? <div id="conn-banner" className="conn-banner" role="alert"><Ico name="shield" size={15} /><span><b>You’re offline.</b> Showing data from {new Date(updated).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}. It refreshes by itself when you’re back.</span></div> : null}
      <AppShell className={rail ? 'rail' : undefined} sidebar={sidebar} density={density === 'compact' ? 'compact' : 'comfort'} tabbar={<TabBar items={tabs} active={navActive} onSelect={onNav} moreItems onMore={() => setSheet(true)} />}>
        <Workspace>
          <TopBar crumbs={crumbs} mobileTitle={game ? (
              <button type="button" className="m-switch" aria-haspopup="listbox" aria-expanded={switcher} aria-label={`${title} · ${game.name}. Switch game`} onClick={(event) => openSwitcher(event.currentTarget)}><span className="mark" aria-hidden="true">{mark ? <img src={iconURL(mark)} alt="" width={24} height={24} /> : <BrandMark size={24} />}</span><span className="m-switch-t"><b>{game.name}</b><small>{platformLabel(game.platform)}</small></span><Ico name="chevron" size={13} /></button>
            ) : <><span className="mark" aria-hidden="true"><BrandMark size={24} /></span><b>{title}</b></>}
            tools={<>
              <SearchButton onClick={() => setPalette(true)} />
              <span className="refresh-cluster"><span className="refresh-updated">Updated {relativeTime(updated)}</span><button ref={refreshButton} type="button" className={`icon-btn${refreshing ? ' spinning' : ''}`} title="Refresh now" aria-label="Refresh now" onClick={() => void refresh()}><Ico name="refresh" size={16} /></button><button ref={refreshMenuButton} type="button" className="icon-btn refresh-menu-button" aria-haspopup="menu" aria-expanded={refreshMenu} title="Refresh options" aria-label="Refresh options" onClick={() => setRefreshMenu((open) => !open)}><Ico name="chevron" size={13} /></button></span>
              {game ? <IngestMeter key={game.id} game={game} /> : null}
              <IconButton icon="link" label="Copy link to this view" onClick={() => void copyLink()} />
              <BellButton ref={bellButton} onClick={() => setBell((open) => !open)} />
              <button type="button" className="icon-btn theme-topbar" title="Switch light/dark theme" aria-label="Switch light/dark theme" onClick={toggleTheme}><Ico name={theme === 'light' ? 'moon' : 'sun'} size={16} /></button>
              {nutbot.usable ? <button type="button" className="btn sm nb-launcher" aria-hidden={nutbot.open || undefined} tabIndex={nutbot.open ? -1 : undefined} aria-label={nutbot.waiting ? 'NutBot, answer ready' : 'NutBot'} onClick={nutbot.toggle}><Ico name="sparkle" size={14} /> <span className="nb-launcher-label">NutBot</span>{nutbot.waiting ? <span className="nb-waiting" aria-hidden="true" /> : null}</button> : null}
            </>} />
          <Page pageKey={pathname}>
            <div id="main">{children}</div>
          </Page>
        </Workspace>
        <WorkspaceSheet page={panel} onClose={closePanel} />
        <MoreSheet open={sheet} onClose={() => setSheet(false)} sections={sheetSections} onSelect={(id) => (game && labels[id] ? onNav(id) : onAccount(id))} />
        <Popover position="fixed" open={refreshMenu} onClose={() => setRefreshMenu(false)} anchor={refreshMenuButton} width={240}>
          <div className="pop-scroll"><p className="refresh-updated">Updated {relativeTime(updated)}</p><button type="button" className="opt" onClick={() => { setRefreshMenu(false); void refresh(); }}><span className="tick"><Ico name="refresh" size={15} /></span><span className="ot">Refresh now</span><span className="oc">this page</span></button><div className="pop-grp"><span className="eyebrow">Auto-refresh</span></div></div>
          <SingleSelect options={[{ value: '0', label: 'Off' }, { value: '1', label: 'Every minute' }, { value: '5', label: 'Every 5 minutes' }, { value: '15', label: 'Every 15 minutes' }]} value={String(auto)} onChange={(value) => { setRefreshMenu(false); setAutoRefresh(Number(value)); }} />
        </Popover>
        <GameSwitcher open={switcher} onClose={() => setSwitcher(false)} anchor={switchAnchor} games={overview.games} current={game} onPick={(next) => navigate({ to: gamePath(next, section) })} onAll={() => navigate({ to: '/' })} onRegister={canManageGames ? () => navigate({ to: '/games/new' }) : undefined} />
        <Popover position="fixed" open={bell} onClose={() => setBell(false)} anchor={bellButton} width={360}><NotificationHistory onClose={() => setBell(false)} /></Popover>
        {copiedLink ? <TransientToast key={copiedLink} title="Link copied" kind="ok" onClose={() => setCopiedLink(0)} /> : null}
        <CommandPalette open={palette} onClose={() => setPalette(false)} items={commands} onAsk={nutbot.usable ? (text) => nutbot.ask(text) : undefined} />
        <ShortcutsDialog open={shortcuts} onClose={() => setShortcuts(false)} />
        <NutBotHost />
      </AppShell>
      <span hidden data-href={href} />
    </>
  );
}
