import { expect, test } from '@playwright/test';
import { abTestsFixture } from './ab-tests-fixture';

for (const theme of ['dark', 'light'] as const) {
  test(`A/B test and audience screens · ${theme}`, async ({ page }, info) => {
    if (info.project.name === 'phone') await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript((value) => localStorage.setItem('avn-theme', value), theme);
    const apiCalls: string[] = [];
    let saved: Record<string, unknown> | undefined;
    await page.route('**/v1/**', async (route) => {
      const path = new URL(route.request().url()).pathname;
      apiCalls.push(path);
      if (path === '/v1/games/demo/experiments' && route.request().method() === 'POST') {
        saved = route.request().postDataJSON();
        await route.fulfill({ status: 201, json: { id: 'new-draft' } });
        return;
      }
      const body = path.endsWith('/experiments/new-draft') && saved
        ? { ...saved, id: 'new-draft', created_by: 'Demo lead', status: 'draft', decision: null, results: null, alerts: [] }
        : abTestsFixture(path);
      await route.fulfill(body === undefined ? { status: 404, json: { detail: 'Missing fixture' } } : { json: body });
    });
    const base = info.project.use.baseURL;
    const open = (path: string) => page.goto(new URL(path, base).href);
    const capture = async (name: string) => {
      if (theme === 'light') await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
      else await expect(page.locator('html')).not.toHaveAttribute('data-theme', 'light');
      const width = await page.locator('main').evaluate((node) => node.scrollWidth - node.clientWidth);
      expect(width, name).toBeLessThanOrEqual(1);
      await page.screenshot({ path: info.outputPath(`${name}.png`), fullPage: true, animations: 'disabled' });
    };

    await open('/games/empty/tests');
    await expect(page.getByText('No tests yet')).toBeVisible();
    await capture('tests-empty');

    await open('/games/demo/tests');
    await expect(page.getByRole('link', { name: 'Shorter tutorial', exact: true })).toBeVisible();
    await capture('tests-list');
    for (const [tab, content] of [
      ['Inbox', /Nothing waiting/i], ['Goals', 'No goals yet'],
      ['Learnings', /Add learning|No learnings/i], ['AI setup', /Add game profile/i],
    ] as const) {
      await page.getByRole('tab', { name: tab }).click();
      await expect(page.getByRole('tabpanel').getByText(content).first()).toBeVisible();
      await capture(`test-tab-${tab.toLowerCase().replace(' ', '-')}`);
    }

    for (const [id, headline] of [['running', /Short tutorial is ahead/], ['finished', /Short tutorial is ahead/], ['safety', /Stopped by a safety check/]] as const) {
      await open(`/games/demo/tests?test=${id}`);
      await expect(page.getByRole('heading', { name: headline })).toBeVisible();
      await expect(page.getByRole('region', { name: 'Measure comparison' })).toHaveCount(0);
      await capture(`result-${id}`);
      if (id === 'safety') {
        await page.getByRole('button', { name: 'Keep current values' }).click();
        await expect(page.getByRole('dialog', { name: 'Keep the current values?' })).toBeVisible();
        await capture('safety-decision');
        await page.keyboard.press('Escape');
      }
      if (id === 'finished') {
        await expect(page.getByRole('button', { name: 'Ship Short tutorial', exact: true })).toBeVisible();
        await page.getByText('Statistics', { exact: true }).click();
        await expect(page.getByRole('columnheader', { name: 'Chance better' })).toBeVisible();
        await capture('result-statistics');
      }
    }

    await open('/games/demo/tests?test=queue-2');
    await expect(page.getByRole('heading', { name: 'Number 2 in the queue' })).toBeVisible();
    await capture('queued-test');
    await open('/games/demo/tests?test=waiting');
    await page.getByRole('button', { name: 'Start test' }).click();
    await expect(page.getByRole('dialog', { name: 'Split players between tests?' })).toBeVisible();
    await expect(page.getByText('Longer gap between ads stops after 42 days')).toBeVisible();
    expect(await page.getByRole('dialog').locator('.table-wrap').evaluate((node) => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(0);
    await capture('split-start');
    await page.keyboard.press('Escape');

    await open('/games/demo/tests?new=1');
    await page.getByRole('textbox', { name: 'Name' }).fill('Quicker tutorial');
    await page.getByRole('textbox', { name: 'Idea' }).fill('A shorter start keeps more players.');
    await page.getByRole('button', { name: 'Choose variables' }).click();
    await page.getByText('tutorial_steps', { exact: true }).click();
    await page.keyboard.press('Escape');
    await capture('test-change');
    await page.getByRole('button', { name: 'Next', exact: true }).click();
    await page.getByLabel('tutorial_steps', { exact: true }).fill('4');
    await capture('test-values');
    await page.getByRole('button', { name: 'Next', exact: true }).click();
    await capture('test-audience');
    await page.getByRole('button', { name: 'Audience', exact: true }).click();
    const searchAudience = page.getByRole('searchbox', { name: 'Search audiences' });
    await expect(searchAudience).toBeFocused();
    await searchAudience.fill('New Android');
    await capture('test-audience-picker');
    await page.keyboard.press('Escape');
    await expect(searchAudience).toHaveCount(0);
    // Players who buy are out until the test adds them, or is aimed at them (then it takes all of them).
    const buyers = page.getByRole('switch', { name: 'Include players who buy' });
    await expect(buyers).toHaveAttribute('aria-checked', 'false');
    await page.getByRole('button', { name: 'Audience', exact: true }).click();
    await page.getByRole('dialog').getByText('Players who buy', { exact: true }).click();
    await expect(buyers).toHaveCount(0);
    await expect(page.getByText('New players', { exact: true })).toHaveCount(0);
    await capture('test-audience-buyers');
    await page.getByRole('button', { name: 'Audience', exact: true }).click();
    await page.getByRole('dialog').getByText('Everyone', { exact: true }).click();
    await expect(page.getByRole('button', { name: 'New players', exact: true })).toHaveAttribute('aria-pressed', 'true');
    await buyers.click();
    await expect(buyers).toHaveAttribute('aria-checked', 'true');
    await capture('test-audience-buyers-added');
    await page.getByRole('button', { name: 'Next', exact: true }).click();
    await expect(page.getByRole('button', { name: 'Create draft' })).toBeVisible();
    await expect(page.getByText(/buyers included/)).toBeVisible();
    await capture('test-goal');
    await page.getByRole('button', { name: 'Goal', exact: true }).click();
    const searchGoal = page.getByRole('searchbox', { name: 'Search measures' });
    await expect(searchGoal).toBeFocused();
    await capture('test-goal-picker');
    await page.keyboard.press('Escape');
    await page.getByText('Estimate time and players', { exact: true }).click();
    await expect(page.getByText('Collect more player data to estimate the duration.')).toBeVisible();
    await page.getByRole('button', { name: 'Create draft' }).click();
    await expect(page).toHaveURL(/test=new-draft/);
    expect(saved).toMatchObject({ name: 'Quicker tutorial', include_buyers: true, goal: 'retention_d1', variants: [
      { id: 'A', values: {} }, { id: 'B', values: { tutorial_steps: 4 } },
    ] });

    await open('/games/empty/audiences');
    await expect(page.getByText('No audiences yet')).toBeVisible();
    await capture('audiences-empty');
    await open('/games/demo/audiences');
    await expect(page.getByRole('button', { name: 'New Android players' })).toBeVisible();
    await capture('audiences-list');
    await page.getByRole('button', { name: 'New Android players' }).click();
    const editor = page.getByRole('dialog');
    await expect(editor.getByRole('button', { name: 'Save audience' })).toBeInViewport();
    await expect.poll(() => editor.evaluate((node) => Math.ceil(node.getBoundingClientRect().right - innerWidth))).toBeLessThanOrEqual(1);
    await capture('audience-editor');
    await editor.getByRole('switch', { name: 'Protected' }).scrollIntoViewIfNeeded();
    await expect(editor.getByRole('button', { name: 'Save audience' })).toBeInViewport();
    await capture('audience-editor-scrolled');

    await open('/games/off/tests');
    await expect(page.getByText('Remote Config isn’t on for this game')).toBeVisible();
    expect(apiCalls.some((path) => /\/off\/(remote-config|audiences|experiments)/.test(path))).toBe(false);
  });
}
