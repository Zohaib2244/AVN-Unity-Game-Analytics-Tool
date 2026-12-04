// UX lint: the mechanical rules of .claude/skills/ux-audit/rules.md, run against a live server on every page.
// Needs a server with data (see the ux-audit skill): AVN_WEB_URL=http://127.0.0.1:8202 npm run ux-lint
// Every finding names its rule. The run fails when there are any, and writes test-results/ux-lint.json.
import { expect, test, type Page } from '@playwright/test';
import { appendFileSync, existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';

type Finding = { rule: string; page: string; where: string; detail: string };

const TOKEN = process.env.AVN_ADMIN_TOKEN || 'local-dev-token-not-a-secret-0123456789';
const SECTIONS = ['overview', 'levels', 'players', 'sessions', 'ads', 'acquisition', 'performance', 'stay', 'risk', 'exports', 'dictionary', 'event-setup', 'live', 'config', 'audiences', 'tests', 'keys', 'settings'];
const WORKSPACE_PAGES = ['/', '/games/new', '/status', '/usage', '/settings', '/team', '/workspaces', '/agent-access', '/ai-agents', '/experimental'];

test.use({ launchOptions: { args: ['--js-flags=--max-old-space-size=1536'] }, extraHTTPHeaders: { Authorization: `Bearer ${TOKEN}` }, viewport: { width: 1440, height: 900 } });

/** Static checks: read the DOM as it is now. Runs inside the page. */
function staticChecks(): Array<Omit<Finding, 'page'>> {
  const out: Array<Omit<Finding, 'page'>> = [];
  const add = (rule: string, where: string, detail: string) => out.push({ rule, where, detail });
  const visible = (el: Element): boolean => {
    const box = (el as HTMLElement).getBoundingClientRect();
    const style = getComputedStyle(el);
    if (box.width <= 1 || box.height <= 1 || /(^|\s)(sr-only|visually-hidden)(\s|$)/.test((el as HTMLElement).className?.toString?.() || '')) return false;
    return style.visibility !== 'hidden' && style.display !== 'none' && !(el as HTMLElement).closest('[hidden]');
  };
  const text = (el: Element): string => (el.textContent || '').replace(/\s+/g, ' ').trim();
  const label = (el: Element): string => {
    const node = el as HTMLElement;
    return `${node.tagName.toLowerCase()}${node.id ? `#${node.id}` : ''}${node.className && typeof node.className === 'string' ? `.${node.className.trim().split(/\s+/)[0]}` : ''} “${text(el).slice(0, 40)}”`;
  };
  const words = (value: string): number => value.split(/\s+/).filter(Boolean).length;
  const inChat = (el: Element): boolean => !!el.closest('dialog, [role=dialog], .nutbot, [class*=nutbot]');

  // R8.5 all direct page blocks use the shared vertical gap.
  for (const stack of document.querySelectorAll('main.content > #main, main.content > #main > .query-region')) {
    const blocks = [...stack.children].filter((el) => visible(el) && !['absolute', 'fixed'].includes(getComputedStyle(el).position));
    for (let i = 1; i < blocks.length; i++) {
      const previous = blocks[i - 1]!;
      const next = blocks[i]!;
      const gap = next.getBoundingClientRect().top - previous.getBoundingClientRect().bottom;
      if (Math.abs(gap - 16) > 1) add('R8.5', label(next), `${gap.toFixed(1)}px after ${label(previous)}, expected 16px`);
    }
  }

  // R1.1 the same words twice in one region
  const reported = new Set<string>();
  for (const region of document.querySelectorAll('aside, nav, header, .panel, .card, [role=toolbar], .toolbar')) {
    if (!visible(region)) continue;
    const seen = new Map<string, number>();
    for (const el of region.querySelectorAll('h1,h2,h3,h4,label,legend,button,a,span,small,strong,p,div')) {
      if (el.children.length > 0 || !visible(el) || el.closest('table, ol.journey-events, [role=row], ul[role=listbox], select, option, [role=listbox], dd, li, .tag, .pill, time, .step-state, .session-chip, .tl-rail, .compact-session-picker')) continue;
      const value = text(el).toLowerCase();
      if (value.length < 4 || value.length > 30 || /^[\d\s.,%$:·—–/+-]+$/.test(value)) continue;
      seen.set(value, (seen.get(value) || 0) + 1);
    }
    for (const [value, count] of seen) if (count > 1 && !reported.has(value)) { reported.add(value); add('R1.1', label(region), `“${value}” appears ${count} times in one region`); }
  }

  // R1.2 subtitle under a title
  for (const heading of document.querySelectorAll('h1, h2, .panel-header h2, .panel-header h3')) {
    if (!visible(heading) || inChat(heading)) continue;
    const next = heading.nextElementSibling || heading.parentElement?.nextElementSibling;
    if (next && next.matches('p, .help, .subtitle, .lede, small') && visible(next) && words(text(next)) > 2 && !/\d/.test(text(next)) && !next.closest('.panel-body, [role=status]')) add('R1.2', label(heading), `subtitle under the title: “${text(next).slice(0, 70)}”`);
  }

  // R1.3 help paragraphs
  for (const el of document.querySelectorAll('p, .help, .foot-note, .note')) {
    if (!visible(el) || inChat(el) || el.closest('table, button, [role=status]:empty')) continue;
    if (el.children.length > 4) continue;
    // An answer or a warning worked out from the data (it carries a number), or text a reviewer chose to keep, is not filler.
    if (el.closest('[data-keep], .answer-line, [role=alert], [role=status]') || /\d/.test(text(el))) continue;
    if (words(text(el)) > 12) add('R1.3', label(el), `${words(text(el))} words of explanation`);
  }

  // R10.2 / R10.3 / R2.2 tables
  const empties = new Set(['—', '–', '-', '·', '']);
  const placeholders = new Set<string>();
  for (const table of document.querySelectorAll('table')) {
    if (!visible(table) || inChat(table)) continue;
    const heads = [...table.querySelectorAll('thead th')];
    const rows = [...table.querySelectorAll('tbody tr')].filter(visible);
    heads.forEach((head, column) => {
      const cells = rows.map((row) => row.children[column]).filter(Boolean) as Element[];
      if (cells.length < 3) return;
      const values = cells.map(text);
      const name = text(head) || `column ${column + 1}`;
      if (new Set(values).size === 1 && values[0] !== '' && (!/^(\d+|[A-Za-z ]+)$/.test(values[0]!) || empties.has(values[0]!))) add('R10.2', `${label(table)} › ${name}`, `every row says “${values[0] || '(blank)'}”`);
      for (const value of values) if (value && value.length <= 8 && /^(—|–|·|-|cost 0|not sent|n\/a)$/i.test(value)) placeholders.add(value.toLowerCase());
      // R2.2 cells in one column made of different parts
      const shape = (value: string): string => value.replace(/[\d,.]+/g, '#').replace(/[A-Za-z]+/g, 'a');
      const shapes = new Set(values.filter((value) => !empties.has(value)).map(shape));
      // Only number columns: a label column (IDs, names, “Under 10s”) is free text by nature.
      const filled = values.filter((value) => !empties.has(value));
      const numeric = filled.filter((value) => /^[\s$+\-−~≈<>]*\d/.test(value)).length >= 0.6 * filled.length;
      if (column > 0 && numeric && shapes.size > 2) add('R2.2', `${label(table)} › ${name}`, `cells have ${shapes.size} different shapes (e.g. ${[...shapes].slice(0, 3).join(' | ')})`);
      // R2.1 cells in one column with different backgrounds
      const tints = new Set(cells.map((cell) => getComputedStyle(cell).backgroundColor).concat(cells.map((cell) => getComputedStyle(cell.firstElementChild || cell).backgroundColor)));
      const real = [...tints].filter((color) => color !== 'rgba(0, 0, 0, 0)');
      if (real.length > 2) add('R2.1', `${label(table)} › ${name}`, `${real.length} different cell backgrounds in one column`);
    });
    // R3.1 sort consistency
    const sortable = heads.filter((head) => head.hasAttribute('aria-sort') || head.querySelector('button, [role=button]') || (head as HTMLElement).onclick);
    if (sortable.length > 0 && sortable.length < heads.filter((head) => text(head)).length) {
      const plain = heads.filter((head) => text(head) && !sortable.includes(head)).map(text);
      add('R3.1', label(table), `some headers sort, these don't: ${plain.join(', ')}`);
    }
  }
  if (placeholders.size > 1) add('R10.3', 'page', `different placeholders for “no value”: ${[...placeholders].join('  ')}`);

  // R3.4 controls in one row match in height
  for (const parent of document.querySelectorAll('.toolbar, [role=toolbar], .panel-header, .filter-bar, .segmented, .actions, header')) {
    if (!visible(parent)) continue;
    const controls = [...parent.querySelectorAll('button, select, input:not([type=checkbox]):not([type=radio]), [role=combobox], .segmented, .seg, .range-modes')].filter(visible);
    const rows = new Map<number, number[]>();
    for (const control of controls) {
      // The buttons of a segmented group sit inside the group's frame: the frame is the control.
      if (control.parentElement?.closest('.segmented, .seg, .range-modes, [role=group], [role=radiogroup], [role=tablist]') && control.tagName === 'BUTTON') continue;
      const box = control.getBoundingClientRect();
      if (box.height < 20) continue;
      const key = Math.round((box.top + box.height / 2) / 6);
      rows.set(key, [...(rows.get(key) || []), Math.round(box.height)]);
    }
    for (const heights of rows.values()) if (heights.length > 1 && Math.max(...heights) - Math.min(...heights) > 3) add('R3.4', label(parent), `controls in one row are ${[...new Set(heights)].join(' / ')}px tall`);
  }

  // R4.1 long native selects
  for (const select of document.querySelectorAll('select')) if (visible(select) && select.options.length > 7) add('R4.1', label(select), `native select with ${select.options.length} options and no search`);

  // R8.2 clipped text
  for (const el of document.querySelectorAll('h1,h2,h3,p,span,td,th,button,a,label,strong')) {
    if (!visible(el) || el.children.length > 2) continue;
    const node = el as HTMLElement;
    if (node.scrollWidth > node.clientWidth + 2 && !node.title && !node.getAttribute('aria-label') && getComputedStyle(node).overflowX !== 'visible' && getComputedStyle(node).textOverflow !== 'ellipsis') add('R8.2', label(el), 'text is cut off with no tooltip');
  }

  // R8.3 nested vertical scroll
  const pageScrolls = document.documentElement.scrollHeight > innerHeight + 4;
  if (pageScrolls) {
    for (const el of document.querySelectorAll('main *, #main *')) {
      const node = el as HTMLElement;
      const style = getComputedStyle(node);
      if ((style.overflowY === 'auto' || style.overflowY === 'scroll') && node.scrollHeight > node.clientHeight + 8 && visible(node) && !node.closest('dialog, [role=dialog], [role=listbox], [role=menu], .nutbot')) add('R8.3', label(node), 'a box scrolls inside a page that also scrolls');
    }
  }

  // R2.4 a percentage carries its count: a cell, tile value or bar label whose only number is a %
  for (const el of document.querySelectorAll('td, .k-v, .metric-value, .stat-value, .kpi, .tile .tv, .hl-count, .heat, .share')) {
    if (!visible(el) || inChat(el) || el.closest('.share') && !el.matches('.share')) continue;
    const value = text(el);
    // Read each text piece on its own: a count and a percentage in two spans have no space between them.
    const pieces: string[] = [];
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) pieces.push(node.textContent || '');
    const numbers = pieces.flatMap((piece) => piece.match(/\d[\d,.]*/g) || []);
    // A share column right beside its count column is fine: the count is on the same row.
    const before = el.matches('td') ? el.previousElementSibling : null;
    if (before && /\d/.test(text(before)) && !/%/.test(text(before))) continue;
    if (/\d%/.test(value) && numbers.length === 1) add('R2.4', label(el), `“${value.slice(0, 30)}” is a percentage with no count beside it`);
  }

  // R1.5 one unit system: sizes come from fileSize (KB/MB/GB), never binary unit names
  const units = (document.querySelector('#main')?.textContent || '').match(/\d\s?(KiB|MiB|GiB|TiB)\b/);
  if (units) add('R1.5', 'page', `“${units[0]}”: sizes use fileSize (KB, MB, GB), not ${units[1]}`);

  // R5.6 the first data row is in the top half of the first screen
  // Data is a table row, a number tile or a chart: a page that leads with tiles has its data on top.
  const firstRow = [...document.querySelectorAll('tbody tr, ol.journey-events li, [role=row], .kpis > *, .metric, .tiles > *, .game-card, svg[role=img], canvas')]
    .filter((row) => visible(row) && !row.closest('thead, .side, nav, .pop'))
    .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top)[0];
  if (firstRow && firstRow.getBoundingClientRect().top > 450) add('R5.6', label(firstRow), `first data row starts at y = ${Math.round(firstRow.getBoundingClientRect().top)} (limit 450)`);

  // R13.1 too many rows in the DOM
  const rowCount = document.querySelectorAll('tbody tr, ol.journey-events li, [role=row]').length;
  if (rowCount > 500) add('R13.1', 'page', `${rowCount} rows in the DOM (virtualize above ~200)`);

  return out;
}

/** Interaction checks: open every popover trigger and test it (R4.2, R4.3). */
async function popoverChecks(page: Page, path: string): Promise<Finding[]> {
  const out: Finding[] = [];
  const triggers = page.locator('#main button[aria-haspopup], #main button[aria-expanded="false"], header button[aria-haspopup]');
  const count = Math.min(await triggers.count(), 12);
  for (let index = 0; index < count; index += 1) {
    const trigger = triggers.nth(index);
    if (!(await trigger.isVisible().catch(() => false))) continue;
    const name = ((await trigger.innerText().catch(() => '')) || (await trigger.getAttribute('aria-label')) || `trigger ${index}`).replace(/\s+/g, ' ').trim().slice(0, 40);
    await page.evaluate(() => window.scrollTo(0, 0));
    try { await trigger.click({ timeout: 1500 }); } catch { continue; }
    await page.waitForTimeout(350);
    // A shared Popover can contain a menu with a sibling search field. Measure the
    // enclosing surface so the search and the scroll boundary belong to the same picker.
    const shared = page.locator('.pop:visible').last();
    const popover = await shared.count() ? shared : page.locator('[role=dialog]:visible, [role=menu]:visible, [role=listbox]:visible, [role=tooltip]:visible, .popover:visible, [data-radix-popper-content-wrapper]:visible, details[open] > :not(summary):visible').last();
    if (await popover.count()) {
      const box = await popover.boundingBox();
      const view = page.viewportSize()!;
      if (box) {
        if (box.height > view.height * 0.6 + 2) out.push({ rule: 'R4.3', page: path, where: `“${name}”`, detail: `opens ${Math.round(box.height)}px tall in a ${view.height}px window (limit 60%)` });
        const before = await page.evaluate(() => window.scrollY);
        await page.mouse.move(box.x + box.width / 2, box.y + Math.min(box.height / 2, 120));
        await page.mouse.wheel(0, 500);
        await page.waitForTimeout(250);
        const after = await page.evaluate(() => window.scrollY);
        if (Math.abs(after - before) > 2) out.push({ rule: 'R4.3', page: path, where: `“${name}”`, detail: 'scrolling over it scrolls the page behind it' });
        const moved = await popover.boundingBox();
        const triggerBox = await trigger.boundingBox();
        if (moved && triggerBox && (moved.y < 0 || moved.y + Math.min(moved.height, 40) > view.height || Math.abs(moved.y - triggerBox.y) > view.height)) out.push({ rule: 'R4.2', page: path, where: `“${name}”`, detail: 'after scrolling it is detached from its trigger or outside the window' });
        const hasSearch = (await popover.locator('input[type=search], input[type=text], input:not([type])').count()) > 0;
        const rows = await popover.locator('[role=option], [role=menuitem], [role=menuitemcheckbox], .opt:not(.locked)').count();
        const items = rows || (await popover.locator('input[type=checkbox]').count());
        if (items > 7 && !hasSearch && !/^“(Last \d+ days|Today|Yesterday|This |All time)/.test(`“${name}”`)) out.push({ rule: 'R4.1', page: path, where: `“${name}”`, detail: `${items} choices and no search field` });
      }
    }
    await page.keyboard.press('Escape');
    await page.waitForTimeout(200);
    if (await popover.count() && await popover.isVisible().catch(() => false)) {
      const stillOpen = await popover.evaluate((el) => document.body.contains(el) && getComputedStyle(el).display !== 'none' && el.getBoundingClientRect().height > 0).catch(() => false);
      if (stillOpen && (await trigger.getAttribute('aria-expanded')) === 'true') out.push({ rule: 'R4.3', page: path, where: `“${name}”`, detail: 'Esc does not close it' });
    }
    await page.mouse.click(2, 2).catch(() => undefined);
  }
  return out;
}

async function gameId(page: Page): Promise<string> {
  const games = await (await page.request.get('/v1/games')).json();
  const list = Array.isArray(games) ? games : games.games || [];
  const biggest = [...list].sort((a: { event_count?: number }, b: { event_count?: number }) => (b.event_count || 0) - (a.event_count || 0))[0];
  if (!biggest) throw new Error('The server has no games. Point AVN_WEB_URL at a server with synthetic data (scripts/benchmark.py generate).');
  return biggest.id;
}

// R13: a player with thousands of events must stay responsive: few DOM rows, fast scrolling.
async function rawEventsChecks(page: Page, name: string): Promise<Finding[]> {
  const out: Finding[] = [];
  const rows = await page.evaluate(() => document.querySelectorAll('#main li, #main tr').length);
  if (rows > 600) out.push({ rule: 'R13.1', page: name, where: 'Raw events', detail: `${rows} list rows in the DOM; long lists must be virtualized` } as Finding);
  const started = Date.now();
  for (let i = 0; i < 10; i++) { await page.mouse.wheel(0, 2500); await page.waitForTimeout(50); }
  const spent = Date.now() - started - 500;
  if (spent > 2500) out.push({ rule: 'R13.2', page: name, where: 'Raw events', detail: `10 scroll steps took ${spent} ms extra; scrolling is janky` } as Finding);
  return out;
}

// R8.4: ad blockers hide page parts whose class or id looks like an ad (EasyList has `##.ad-widgets`).
// The generic EasyList hiding rules (no site named) are run against every page. The list is downloaded
// once into test-results/ (AVN_EASYLIST names a local copy instead); without it the check is skipped.
async function blockerSelectors(): Promise<string[]> {
  const local = process.env.AVN_EASYLIST || 'test-results/easylist.txt';
  if (!existsSync(local)) {
    try {
      const response = await fetch('https://easylist.to/easylist/easylist.txt');
      if (!response.ok) return [];
      mkdirSync('test-results', { recursive: true });
      writeFileSync(local, await response.text());
    } catch { return []; }
  }
  return readFileSync(local, 'utf8').split('\n').filter((line) => line.startsWith('##')).map((line) => line.slice(2).trim()).filter(Boolean);
}

async function blockerChecks(page: Page, name: string, selectors: string[]): Promise<Finding[]> {
  const hits = await page.evaluate((all) => {
    const found = new Set<string>();
    const test = (group: string[]) => {
      try {
        for (const el of document.querySelectorAll(group.join(','))) {
          if (!el.closest('#main, .side, .app')) continue;
          const which = group.length === 1 ? group[0] : group.find((one) => { try { return el.matches(one); } catch { return false; } });
          if (which) found.add(`${el.tagName.toLowerCase()}${el.id ? `#${el.id}` : ''}${el.classList.length ? `.${[...el.classList].join('.')}` : ''} ← ##${which}`);
        }
      } catch { if (group.length > 1) for (const one of group) test([one]); }
    };
    for (let i = 0; i < all.length; i += 400) test(all.slice(i, i + 400));
    return [...found].slice(0, 10);
  }, selectors);
  return hits.map((hit) => ({ rule: 'R8.4', page: name, where: hit.split(' ← ')[0]!, detail: `ad blockers hide it (EasyList ${hit.split(' ← ')[1]}); rename the class or id` }));
}

/** R7.2: loading Games adds no page reads to any game (live state, icons and the account are background). */
async function usageChecks(page: Page): Promise<Finding[]> {
  const perGame = async (): Promise<Map<string, number> | null> => {
    const response = await page.request.get('/v1/usage?days=1');
    if (!response.ok()) return null;
    const report = (await response.json()) as { by_game: Array<{ game_id: string; name: string; count: number }> };
    return new Map(report.by_game.filter((row) => row.game_id).map((row) => [`${row.name} (${row.game_id})`, row.count]));
  };
  const before = await perGame();
  if (!before) return [];
  await page.goto('/');
  await page.waitForLoadState('networkidle', { timeout: 15000 }).catch(() => undefined);
  await page.waitForTimeout(7000); // the server writes its usage buffer every 5 s
  const after = (await perGame()) ?? new Map<string, number>();
  return [...after].filter(([game, count]) => count > (before.get(game) ?? 0))
    .map(([game, count]) => ({ rule: 'R7.2', page: '/', where: game, detail: `loading Games added ${count - (before.get(game) ?? 0)} page reads` }));
}

const findings: Finding[] = [];

test.describe.configure({ mode: 'serial' });

test('UX lint', async ({ page: first, context }) => {
  let page = first;
  test.setTimeout(15 * 60 * 1000);
  const id = await gameId(page);
  const heavy = process.env.AVN_HEAVY_PLAYERS ? process.env.AVN_HEAVY_PLAYERS.split(',') : [];
  const paths = [...WORKSPACE_PAGES, ...SECTIONS.map((section) => `/games/${id}/${section}`), ...heavy.map((player) => `/games/${id}/players?player=${player}`)];
  await page.addInitScript(() => { localStorage.setItem('avn-boot-day', new Date().toISOString().slice(0, 10)); });
  const blocked = await blockerSelectors();
  findings.push(...(await usageChecks(page)));
  for (const path of paths) {
    const name = path.replace(id, ':game');
    mkdirSync('test-results', { recursive: true });
    appendFileSync('test-results/ux-lint-progress.log', `${new Date().toISOString()} ${name}\n`);
    try {
      await page.goto(path);
      await page.locator('#main').waitFor({ state: 'visible', timeout: 15000 }).catch(() => undefined);
      await page.waitForLoadState('networkidle', { timeout: 15000 }).catch(() => undefined);
      await page.waitForTimeout(Number(process.env.AVN_LINT_WAIT || 800));
      for (const finding of await page.evaluate(staticChecks)) findings.push({ ...finding, page: name });
      if (blocked.length) findings.push(...(await blockerChecks(page, name, blocked)));
      findings.push(...(await popoverChecks(page, name)));
      if (path.includes('?player=')) findings.push(...(await rawEventsChecks(page, name)));
    } catch (error) {
      const message = String((error as Error).message).split('\n')[0];
      findings.push({ rule: 'R13.3', page: name, where: 'page', detail: `the page crashed or hung the browser: ${message}` });
      page = await context.newPage();
    }
  }
  const unique = [...new Map(findings.map((finding) => [`${finding.rule}|${finding.page}|${finding.where}|${finding.detail}`, finding])).values()];
  unique.sort((a, b) => a.rule.localeCompare(b.rule, undefined, { numeric: true }) || a.page.localeCompare(b.page));
  mkdirSync('test-results', { recursive: true });
  writeFileSync('test-results/ux-lint.json', JSON.stringify(unique, null, 2));
  const report = unique.map((finding) => `${finding.rule.padEnd(5)} ${finding.page}  ${finding.where}: ${finding.detail}`).join('\n');
  expect(unique, `\n${unique.length} UX findings (details in test-results/ux-lint.json)\n\n${report}\n`).toEqual([]);
});
