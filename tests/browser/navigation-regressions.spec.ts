import { test, expect, installPlayerFixture } from '../../web/e2e/player-fixture';

test.beforeEach(async ({ page }) => {
  await installPlayerFixture(page);
  await page.addInitScript(() => {
    localStorage.setItem('avn-boot-day', new Date().toISOString().slice(0, 10));
  });
});

test('Undo restores a hidden parameter without closing player details', async ({ page }) => {
  await page.goto('/games/viewer-game/levels?level=12&player=player-one');
  const dialog = page.getByRole('dialog', { name: 'Player details', exact: true });
  const parameter = dialog.locator('.chip-key[title="Hide score in every event"]').first();
  await parameter.click();
  await expect(dialog.locator('.chip-key').filter({ hasText: /^score$/ })).toHaveCount(0);
  await page.getByRole('button', { name: 'Undo', exact: true }).click();
  await expect(dialog).toBeVisible();
  await expect(dialog.locator('.chip-key').filter({ hasText: /^score$/ }).first()).toBeVisible();
  expect(new URL(page.url()).searchParams.get('player')).toBe('player-one');
});

test('Levels view switches reliably and survives refresh and browser history', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('avn-levels-view-viewer-game', JSON.stringify('compare')));
  await page.goto('/games/viewer-game/levels');
  const views = page.getByRole('group', { name: 'Levels view', exact: true });
  for (let index = 0; index < 3; index++) {
    await views.getByRole('button', { name: 'Level flow', exact: true }).click();
    await expect(page.locator('.levels-grid')).toBeVisible();
    await expect(views.getByRole('button', { name: 'Level flow', exact: true })).toHaveAttribute('aria-pressed', 'true');
    await page.reload();
    await expect(page.locator('.levels-grid')).toBeVisible();
    await views.getByRole('button', { name: 'Compare releases', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Compare releases', exact: true })).toBeVisible();
  }
  await page.goto('/games/viewer-game/players');
  await page.goBack();
  await expect(page.getByRole('heading', { name: 'Compare releases', exact: true })).toBeVisible();
});

test('Game selector stays beside its trigger on a scrolled page', async ({ page }, info) => {
  await installPlayerFixture(page, { levelCount: 60 });
  await page.goto('/games/viewer-game/levels?view=table');
  await expect(page.locator('[data-level-row]').first()).toBeVisible();
  await page.evaluate(() => window.scrollTo(0, 300));
  const trigger = page.locator(info.project.name === 'phone' ? '.m-switch' : '.game-switch');
  await trigger.click();
  const picker = page.locator('.game-pop');
  await expect(picker).toBeVisible();
  const viewport = page.viewportSize()!;
  if (info.project.name !== 'phone') {
    const anchor = (await trigger.boundingBox())!;
    await expect.poll(async () => Math.abs((await picker.boundingBox())!.y - anchor.y - anchor.height - 6)).toBeLessThan(2);
    await page.evaluate(() => window.scrollTo(0, 500));
    await expect.poll(async () => Math.abs((await picker.boundingBox())!.y - (await trigger.boundingBox())!.y - anchor.height - 6)).toBeLessThan(2);
  }
  await expect.poll(async () => { const rect = (await picker.boundingBox())!; return rect.y >= 0 && rect.y + rect.height <= viewport.height + 1; }).toBe(true);
  await page.screenshot({ path: info.outputPath('game-selector.png'), animations: 'disabled' });
  if (info.project.name !== 'phone') {
    await page.keyboard.press('Escape');
    await page.getByRole('button', { name: 'Refresh now', exact: true }).evaluate((el) => (el as HTMLElement).focus({ preventScroll: true }));
    const crumb = page.locator('.crumbs > span:nth-child(2) > .crumb-link');
    // Some browsers do not focus buttons on click. The old fallback used the unrelated focused footer.
    await crumb.dispatchEvent('click');
    const anchor = (await crumb.boundingBox())!;
    await expect.poll(async () => Math.abs((await picker.boundingBox())!.y - anchor.y - anchor.height - 6)).toBeLessThan(2);
  }
});

test('Continue toast offers each browser its own last view while Home and direct links stay predictable', async ({ page, browser }, info) => {
  await page.goto('/games/viewer-game/levels?view=table');
  await expect(page.locator('.levels-grid')).toBeVisible();
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Test games', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Continue', exact: true }).click();
  await expect(page).toHaveURL(/\/games\/viewer-game\/levels\?view=table$/);

  const otherBrowser = await browser.newContext({ baseURL: info.project.use.baseURL });
  try {
    const other = await otherBrowser.newPage();
    await installPlayerFixture(other);
    await other.addInitScript(() => localStorage.setItem('avn-boot-day', new Date().toISOString().slice(0, 10)));
    await other.goto('/');
    await expect(other.getByRole('heading', { name: 'Test games', exact: true })).toBeVisible();
    await other.goto('/games/viewer-game/players');
    // Let the page finish opening, so it is the one this browser remembers.
    await expect(other.getByRole('heading', { name: 'Players', exact: true, level: 1 })).toBeVisible();
    await other.goto('/');
    await expect(other.getByRole('heading', { name: 'Test games', exact: true })).toBeVisible();
    await other.getByRole('button', { name: 'Continue', exact: true }).click();
    await expect(other).toHaveURL(/\/games\/viewer-game\/players$/);
    // Once per browser session: back on Games there is no second offer, and the bell never kept one.
    await page.goto('/');
    await expect(page.getByRole('link', { name: 'Viewer test', exact: true })).toBeVisible();
    await expect(page.getByText('Continue where you left off?')).toHaveCount(0);
    await page.getByRole('button', { name: /Notifications/ }).click();
    await expect(page.locator('.pop').getByText('Continue where you left off?')).toHaveCount(0);
    await page.keyboard.press('Escape');
    // A new browser session (its session cookie gone) offers this browser's own last view again.
    await page.context().clearCookies();
    await page.goto('/');
    await expect(page.getByText('Continue where you left off?')).toHaveCount(1);
    await page.getByRole('button', { name: 'Continue', exact: true }).click();
    await expect(page).toHaveURL(/\/games\/viewer-game\/levels\?view=table$/);
  } finally { await otherBrowser.close(); }

  // An explicit shared link wins over memory. In-app Home does not bounce back.
  await page.goto('/games/viewer-game/players?player=player-two');
  await expect(page.locator('.player-page .player-view-id')).toHaveText('player-two');
  await page.getByRole('button', { name: '← Players', exact: true }).click();
  if (info.project.name === 'phone') {
    await page.getByRole('button', { name: /Switch game$/ }).click();
    await page.locator('.game-pop').getByRole('button', { name: 'All games', exact: true }).click();
  } else {
    await page.locator('a.brand').click();
  }
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole('heading', { name: 'Test games', exact: true })).toBeVisible();
});

test('slow or failed workspace totals do not block the game list or navigation', async ({ page }) => {
  let release: () => void = () => {};
  const wait = new Promise<void>((resolve) => { release = resolve; });
  const game = { id: 'viewer-game', name: 'Viewer test', bundle_id: 'com.example.viewer', platform: 'android', created_at: '2026-10-24T10:00:00Z', workspace_id: 'test' };
  await page.route('**/v1/overview?*', async (route) => {
    if (new URL(route.request().url()).searchParams.get('totals') === 'false') {
      await route.fulfill({ json: {
        games: [game], totals_ready: false, events: null, today: null, dau_today: null, anonymous_today: null,
        active_keys: 1, ingest_url: '/v1/events', analytics_thresholds: { levels_min_players: 1, funnels_min_players: 1, retention_min_users: 1 },
      } });
    } else {
      await wait;
      await route.fulfill({ status: 500, json: { detail: 'Workspace totals timed out' } });
    }
  });
  try {
    await page.goto('/');
    await expect(page.getByRole('link', { name: 'Viewer test', exact: true })).toBeVisible();
    await expect(page.locator('.game-card .card-dau').first()).toContainText('Loading…');
    await expect(page.getByText('A simple start', { exact: true })).toHaveCount(0);
    await page.goto('/games/viewer-game/levels');
    await expect(page.getByRole('heading', { name: 'Levels', exact: true })).toBeVisible();
    const failure = page.waitForResponse((response) => response.url().includes('/v1/overview?') && response.status() === 500);
    release();
    await failure;
    await page.getByRole('button', { name: 'Players', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Players', exact: true, level: 1 })).toBeVisible();
    await expect(page.getByText('Couldn’t open your workspace.')).toHaveCount(0);
    await page.goto('/');
    await expect(page.locator('.game-card .card-dau').first()).toContainText('Unavailable');
    await expect(page.getByRole('button', { name: 'Try again', exact: true })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Viewer test', exact: true })).toBeVisible();
  } finally { release(); }
});

test('Game ingest status belongs to the top bar at every width', async ({ page }, info) => {
  await page.route('**/v1/games/viewer-game/health/live', (route) => route.fulfill({ json: {
    now: '2026-10-24T10:00:00Z', last_event_at: '2026-10-24T09:59:50Z',
    per_minute: 35.8, events_24h: 42, players_now: 5, recent_minutes: 5,
    hourly: [{ hour: '2026-10-24T09', events: 42 }], versions: [], stored_bytes: 4096,
  } }));
  await page.goto('/games/viewer-game/levels');
  const status = page.getByRole('button', { name: 'Ingest status: Live' });
  await expect(page.locator('.topbar').getByRole('button', { name: 'Ingest status: Live' })).toBeVisible();
  await expect(page.locator('.side .ingest-trigger')).toHaveCount(0);
  const rate = status.getByText('36/min', { exact: true });
  if (info.project.name === 'wide') await expect(rate).toBeVisible();
  else await expect(rate).toBeHidden();
  await status.click();
  const panel = page.locator('.ingest-pop');
  await expect(panel.getByText('events in 24 h', { exact: true })).toBeVisible();
  await expect.poll(async () => {
    const anchor = (await status.boundingBox())!;
    return Math.abs((await panel.boundingBox())!.y - anchor.y - anchor.height - 6);
  }).toBeLessThan(2);
  await page.keyboard.press('Escape');
  await expect(panel).toBeHidden();
});

test('Workspace pages open over a game page and close back to it, filters and player kept', async ({ page }, info) => {
  const start = '/games/viewer-game/players?player=player-two&sort=events';
  await page.goto(start);
  await expect(page.locator('.player-page .player-view-id')).toHaveText('player-two');
  const open = async (label: string) => {
    if (info.project.name === 'phone') {
      await page.getByRole('button', { name: 'More', exact: true }).click();
      await page.getByRole('dialog', { name: 'More' }).getByRole('button', { name: label, exact: true }).click();
    } else {
      await page.locator('.acct-btn').click();
      await page.getByRole('menuitem', { name: label, exact: true }).click();
    }
  };
  const sheet = page.locator('.ws-sheet .drawer');
  const kept = (url: string) => {
    const address = new URL(url);
    expect(address.pathname).toBe('/games/viewer-game/players');
    expect(address.searchParams.get('player')).toBe('player-two');
    expect(address.searchParams.get('sort')).toBe('events');
  };

  await open('Settings');
  await expect(sheet.getByRole('heading', { name: 'Settings', exact: true })).toBeVisible();
  expect(new URL(page.url()).searchParams.get('panel')).toBe('settings');
  kept(page.url());
  // The sheet's header is the title: the page's own big title is not drawn again.
  await expect(sheet.locator('h1')).toHaveCount(0);
  // The game page stays underneath with its open player.
  await expect(page.locator('.player-page .player-view-id')).toHaveText('player-two');
  await page.keyboard.press('Escape');
  await expect(sheet).toHaveCount(0);
  expect(new URL(page.url()).searchParams.has('panel')).toBe(false);
  kept(page.url());
  await expect(page.locator('.player-page .player-view-id')).toHaveText('player-two');

  // Back closes it too, and does not leave the game page.
  await open('Server status');
  await expect(sheet.getByRole('heading', { name: 'Server status', exact: true })).toBeVisible();
  await page.goBack();
  await expect(sheet).toHaveCount(0);
  kept(page.url());

  // A link with the panel opens it; closing it keeps the rest of the address.
  await page.goto(`${start}&panel=team`);
  await expect(sheet.getByRole('heading', { name: 'Team', exact: true })).toBeVisible();
  await sheet.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(sheet).toHaveCount(0);
  kept(page.url());

  // The page's own route still shows the full page.
  await page.goto('/team');
  await expect(page).toHaveTitle(/^Team · AVN Analytics$/);
  await expect(page.locator('#main')).toBeVisible();
  await expect(sheet).toHaveCount(0);
});

test('Workspace pages have a workspace sidebar with the current page highlighted', async ({ page }, info) => {
  test.skip(info.project.name === 'phone', 'Phones use the tab bar');
  await page.goto('/status');
  const nav = page.locator('.side .nav-links');
  for (const label of ['Games', 'Team', 'Agent access', 'Server status', 'Usage', 'Settings', 'Workspaces']) {
    await expect(nav.getByRole('button', { name: label, exact: true })).toHaveCount(1);
  }
  await expect(nav.locator('[aria-current="page"]')).toHaveText(/Server status/);
  await nav.getByRole('button', { name: 'Team', exact: true }).click();
  await expect(page).toHaveURL(/\/team$/);
  await expect(nav.locator('[aria-current="page"]')).toHaveText(/Team/);
});
