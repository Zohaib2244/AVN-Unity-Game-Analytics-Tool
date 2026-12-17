# AGENTS.md

Guidance for AI coding agents (Claude Code, Codex, ...) working in this repo.
`CLAUDE.md` is a symlink to this file.

## What this is

AVN Analytics: a self-hosted event analytics pipeline for Unity games.
FastAPI + ClickHouse, a Unity SDK, a private admin
website with dashboards, and agent-friendly exports. See `README.md` for the
full picture; `DEPLOYMENT.md` for self-hosting.

## Layout

- `avn_analytics/api.py` — public ingest and private admin app factories; ClickHouse is required.
- `avn_analytics/storage.py` — event ingest, games, keys and dictionary; every event and app record lives in ClickHouse. Icons, exports and NutBot working files use `AVN_DATA_DIR`.
- `avn_analytics/ch/` — connections, query limits and cancellation, migrations (`schema/`), event inserts, versioned records and all page/tool/export reads.
- `ch/filters.py` — shared filters, rules, conditions, segments and read-time interpretation. Bind values with `Binder`; use `FINAL` for exact counts.
- `ch/pages/` — dashboard reads; `ch/tool_reads.py` — NutBot/MCP reads; `ch/exports.py` — native Parquet and JSONEachRow streams.
- Shared modules (`insights.py`, `journeys.py`, `stories.py`, `rules.py`, `ads.py`, `session_report.py`, etc.) retain answer wording, validation and pure helpers used by ClickHouse. Levels keeps the bounded per-player walk; there are no SQLite readers or summaries.
- `ch/records.py`, `game_records.py`, `account_records.py`, `per_game_records.py`, `usage_records.py` — synchronous versioned app-record writes. One writer process per table, in-process locks, visible row last for multi-step writes. See `docs/clickhouse/RECORDS.md`.
- `avn_analytics/level_tail.py` — the website's Levels chart and Occurrence & drop tab pass `group_tail`: a very long game's rarely reached levels are counted as ranges (at most 1,500 rows; the rule is in the module notes), in the query itself (`ch/pages/level_progress_sql.py` `tail`). NutBot, MCP and every other read stay per level. `tests/test_ch_level_tail.py` pins it against a squeezed-game oracle; The plan pass behind `group_tail` (`ch/pages/levels.py` `tail_of`) reads only candidate level events and is kept per selection by `level_tail.PlanCache` (`AVN_LEVEL_PLAN_SECONDS`, shared by the chart and features reads of a page; a kept plan can place the ranges slightly off but never changes a count). `scripts/bench_level_tail.py` times it and counts the queries.
- `avn_analytics/materialize.py` — worker control, heartbeat and daily database-health samples; no facts backfill or summary catch-up.
- `avn_analytics/db_health.py` + `ch/pages/health.py` — parts, merges, disk, memory, load and worker health from ClickHouse system tables and records.
- `avn_analytics/auth.py`, `mcp_keys.py`, `nutbot_chats.py`, `nutbot_reports.py`, `costs.py`, `usage.py` — app services backed by ClickHouse records.
- `avn_analytics/game_memory.py` — the next-build list (findings and decisions are history notes). `mcp_write.py` holds the memory tools an MCP key may write with, and only for keys the admin lets write (`can_write`); with NutBot's test tools they save drafts and proposals. `mcp_manage.py` holds the tools that run the whole A/B and Remote Config pipeline for a key with `can_run_tests` and/or `can_edit_config` (edit and delete drafts, start, pause, stop, queue, ship winners; variables, overrides, publish, roll back): each calls the same function as the website's button, needs a `why`, is audited as `mcp:<key name>` via the AI, and can't change `ai_mode`; the key's permissions are its authorisation, so the game's NutBot/planner `ai_mode` does not gate it (`tests/test_game_memory.py`, `tests/test_mcp_manage.py`, `docs/game-manager.md`)
- `avn_analytics/remote_config.py` + `config_api.py` — Remote Config: draft variables and overrides, published snapshots (`rc_versions`; a game is only served a published one), build manifests, variable requests, the audit log and `serve` (pure: one request → values, live keys and per-key provenance). `POST /v1/config` notes new builds and batches bounded, hashed delivery counters to `config_delivery_stats` every 30 seconds; this is the one extra ingest write path, best effort and never allowed to fail a config response. A settings change makes a new version with the previous config part, so an unfinished draft is never published by it. Every other write is the admin app's, under the game's lock, the version row last. Delivery stats read at `/v1/games/{id}/remote-config/stats`. Contract: `docs/remote-config.md` and `docs/experiments/SDK.md`.
- `avn_analytics/experiment_queue.py` — the test queue: drafts a lead lined up, started in order by the experiments pass while fewer than `tests_at_once` tests run. An answered test ends to make way for one that can start; nothing is ever shipped by it. Rules: `docs/experiments/PLAN.md`.
- `avn_analytics/agent_story.py` — `get_story`: one variable, test or audience with its reason, requests, overrides, tests, proposals, learnings and audit timeline. Variables, tests and audiences cannot be saved without their reason (description, idea), and a test that ends without a decision writes a learning (`experiment_ai.learn_from_end`). Agent guides: `nutbot_skills/remote-config.md`, `experiments.md`.
- `avn_analytics/features.py` — experimental features switched on per game by an admin (`game_features`; `AVN_REMOTE_CONFIG=true` forces Remote Config on). The Config routes answer 404 "turned off" without it; `POST /v1/config` answers 200 with `"off": true` so phones drop cached values.
- `avn_analytics/releases.py` — Game info Timeline and `get_history` show builds and their event changes, release notes from `POST /v1/releases`, published config versions, dictionary audit entries and hand-written notes. Version comparisons also use release history.
- `avn_analytics/game_info.py` + `ch/pages/game_info.py` — Game info About and `get_about_game` show the all-time builds and event catalog, SDK versions and published config. See `docs/game-page.md`.
- `avn_analytics/nutbot*.py`, `nutbot_skills/` — assistant, ACP agents, tools, chats and saved findings; `mcp_server.py` serves only `READ_ONLY_TOOLS` to outside agents.
- `avn_analytics/website.py` — serves the Vite output from `avn_analytics/static/` (gitignored).
- `web/` — React 18, strict TypeScript, Vite, `@avn/ui`, TanStack Query/Router/Table/Virtual and Motion. See `web/PORTING.md`.
- `avn_analytics/skill/`, `avn_events_standard/`, `sdk/` — export guidance, events standard and built Unity SDK package.
- `tests/` — ClickHouse integration and API tests, pure helper/browser tests. `tests/golden/*.json` holds frozen SQLite expected answers; `games.jsonl.gz` holds their deterministic synthetic input. `golden()` loads answers; `ch_pages.differences` and documented settled normalisers pin intentional differences (`docs/clickhouse/DIFFERENCES.md`). Never regenerate expected answers from the implementation being tested.

## Commands

```bash
scripts/setup.sh   # create .venv, install Python deps and `npm ci` in web/ (run once per checkout/worktree; needs Node 20+)
scripts/check.sh   # web typecheck + Vitest + build, then ruff check + ruff format --check + pytest — must pass before you finish
                   # tests run on up to 3 workers; AVN_TEST_JOBS=1 runs them one by one (less memory)
scripts/dev.sh     # admin website on 127.0.0.1:${PORT:-8201} with a throwaway ./data (serves the last web build)
cd web && npm run dev   # live-reloading website on 127.0.0.1:5190, proxying /v1 to the server above
cd web && npm run e2e   # Playwright screenshot self-check at three widths (needs scripts/dev.sh running)
scripts/release.sh # (owner) run the gate, tag main vX.Y.Z, push, GitHub release page (scripts/release-page.sh); works from a branch that is ahead of main (fast-forwards main, even when another worktree holds it)
scripts/deploy.sh  # (owner) deploy the newest tag on the server, health-checked, auto-rollback, push alert (scripts/notify.sh)
scripts/nutbot_questions.py [--json out.json]  # can NutBot's tools answer real questions: checked against raw events of a synthetic game, spends no allowance
docker compose exec -T admin python - < scripts/nutbot_usage.py  # (owner) read-only: which tools real answers used, totals only
```

`scripts/setup.sh` caches the pinned ClickHouse binary (checksum verified); tests start an
isolated temporary server and databases. Docker is not needed for tests. `scripts/dev.sh`
starts a local ClickHouse too. Never point tests at real data.

## Rules

- Run `scripts/check.sh` before saying you are done, and fix what it reports. A change is not finished while it fails.
- Behaviour changes need tests in `tests/`. Bug fixes get a test that fails without the fix.
- Ruff: line length 100, rules E/F/I/UP/B (see `pyproject.toml`). Format with `.venv/bin/ruff format`.
- New configuration goes through environment variables, documented in `.env.example` and the Configuration table in `README.md`.
- Never commit `.env`, anything under `data/`, API keys or tokens. Never read or modify real data directories.
- Keep the repo generic: no hostnames, IPs, domains or personal deployment details. Per-server settings live outside git (`.env`, `compose.override.yaml`, both gitignored; commit only the `*.example`).
- Releases and deploys are the owner's job: `scripts/release.sh` tags and pushes, `scripts/deploy.sh` updates the server. Agents never run them.
- Version numbers: bug fixes, UI fixes and other small changes bump only the patch number (`scripts/release.sh patch`, e.g. 0.6.1 → 0.6.2). The minor number (0.6 → 0.7) is raised only for a major change that the owner has said is ready and all is well. Never pick `minor` or `major` on your own. The website stays on 0.6.x and the Unity SDK on 1.2.x until the owner says otherwise, and every version change, patch included, is confirmed with the owner first.
- UX: the rules are `.claude/skills/ux-audit/rules.md` (every rule has a check). Read them before changing UI. Do **not** use the `avn-design` / `avn-ux` skills on this project; where the notes below conflict with rules.md, rules.md wins.
  - Stack (from `ux/references/stack.md`): React 18 + TypeScript (strict) + Vite, plain CSS, Motion (`motion/react`), `@avn/ui` for every shared component (shell, nav, drawer, dialogs, pickers, toasts, command palette, tags, KPIs, charts, rule editor, highlights, NutBot panel), TanStack Query for server data, TanStack Router for routes and URL state, TanStack Table/Virtual for dense tables, Radix through `@avn/ui`, Vitest + Testing Library for tests, Playwright for the three-width screenshot check. No CSS-in-JS. shadcn/ui (with Tailwind) is the chosen direction for new components; the migration plan is not settled yet.
  - `@avn/ui` is vendored as a tarball in `web/vendor/` (it is not on npm). To update it: clone AVN-Style, `npm install && npm run build`, `cd packages/ui && npm pack`, copy the `.tgz` over and `npm install` in `web/`.
  - Colours, fonts and shapes come only from the contract roles (`--bg`, `--panel`, `--text`, `--accent`, ...) loaded from `@avn/ui/css/avn-family/tokens.css`; app CSS lives in `web/src/styles/` (`legacy.css` = the pre-React page rules, `pages.css`, `shell.css`, `briefing.css`, `flavour.css`, `app.css` for new rules) and uses roles only. Fonts are self-hosted in `web/public/fonts/` because the Content-Security-Policy only allows this origin; the CSP also forbids inline `<script>`/`<style>`/`style=""` in markup (React's `style={{}}` props are set through the CSSOM and are fine).
  - Data: `useRead` (reads, shared cache, previous answer shown while a new one loads) and `write` (any change; clears the cache) in `web/src/api/`; never `fetch` directly except for binary downloads. Loading, errors, empty states, toasts (Undo for reversible actions), typed-name confirmations and definitions are in `web/src/components/feedback.tsx`. Animation goes through `motion/react` or `@avn/ui` components, opacity and transform only, once, honouring reduced motion.
  - A page follows one pattern from the skill (briefing overview, list, settings, ...): summary before detail, one accent-filled button per area, every state has a word, three widths (wide, rail, phone tab bar), dark and light, two palettes checked (`npm run e2e` takes the screenshots).
  - Pure browser logic that must agree with the server (`web/src/lib/conditions.ts`, `player-events.ts`) is written in erasable TypeScript so `tests/test_conditions.py` and `tests/test_player_events.py` can run it directly with Node.
- Conditions and filters have one home each. Dashboard filters: `FilterBar`/`useFilters` (`components/Filters.tsx`) with `filterQuery`/`filterBody` (`lib/filters.ts`), on every page that reads events. Event rules (an event, optionally with a parameter test): the comparisons live in `lib/conditions.ts` (`RULE_OPS`, `CONDITION_OPS`) and `models.py` (`RuleOp`, `ConditionOp`); the editor is `RuleFields`/`RuleList` in `components/EventRule.tsx` (funnel steps, player rules and columns, group behaviours/outcomes/exclusions) and `ConditionEditor` for highlight trees. Don't write another operator list or event/parameter/value row; extend these. Server-side matching is in `ch/filters.py`; `tests/test_ch_filters.py` and `tests/test_conditions.py` pin agreement and documented differences.
- Keep every raw event indefinitely. Never clean up real data files or detached ClickHouse parts as part of a change.
- Don't push, merge or open PRs yourself; leave the branch for review.

## UI changes are checked in the browser

Tests passing does not make a UI change done. Before you say a UI change is finished, use the `ui-review` skill (`.claude/skills/ui-review/SKILL.md`): build to `ux-audit/rules.md`, open the running app with realistic data at wide, rail and phone widths and in every interactive state (dropdowns open, open and scrolled, long lists, after adding a column), run `npm run ux-lint`, compare with the approved prototype, and for page-level changes have a separate agent run the `ux-audit` skill. Say which screens, states and widths you looked at.

Things the owner has already said they don't like (don't make them again):

- Column headings that don't line up with their cells; values clipped or cut off.
- Widgets in a ragged grid with big gaps instead of balanced columns.
- A built screen that doesn't match the prototype they approved.
- Analytical screens with many percentage columns and no plain-words answer; a column or number whose meaning isn't stated.
- Main information buried among settings and secondary detail; everything on a page given the same weight.
- Rows of controls stacked above the data: a page's tools share one line, and the first rows of data are on the first screen.
- The same thing said twice on one screen (the date range, the chosen build, a count, a panel title repeating its tab), or one measure under two names.
- Columns that say the same on every row; a number in a column that does not line up with the ones above and below it (keep one decimal, put any extra count before the figure).
- Totals set in the pixel face: figures use the number face, titles keep the pixel face.
- A box that scrolls inside a page that also scrolls, on wide screens.

## Design preferences

- NutBot opens and closes with one smooth horizontal slide of the whole panel; no bounce, scale or nested panel animation.
- NutBot keeps the message field and Send visible above its settings; controls reserve their own space and never overlap or squeeze labels into slivers.
- NutBot Usage shows allowance limits and reset times only; omit token, cost and answer totals.
- NutBot keeps chat history above the conversation, settings away from the composer, one slash per command, and no Cheap shortcut or bottom help paragraphs.
- Player details always start on Raw Events, keep a steady size across tabs, and offer a copy icon for the full player ID that briefly animates into a tick without a success toast. The Levels popup fades out when dismissed, including by clicking its background.

- A player opened from Players is a page (NutBot stays usable beside it); the centred viewer is only for players opened from Levels, which does not show NutBot. Never move the viewer to the screen edge or stack it beside NutBot.
- NutBot's sidebar (pin) button sits at the start of its header, never at the screen edge, and works like Zen's sidebar: pinned it docks and the page makes room; unpinned it floats, shows when the mouse rests on the screen's right edge and hides when the mouse moves away (touch devices get a Hide button instead). The launcher steps aside while the panel is open, so "NutBot" is never shown twice.
- Undo and notification actions keep the current page and player viewer open; picker positions follow their trigger through scrolling.
- Home opens Games with a browser-local Continue toast. Remember the last page separately for each account and workspace; selections and filters stay browser-specific.

- Complex analytical comparisons use guided steps, with a short visible summary of the choices; avoid crowding every setup field onto one screen.

- Analytical tools open with task shortcuts and reusable, named saved groups. Do not phrase shortcuts as questions or add built-in presets until the owner supplies them. Keep setup and statistical detail optional; extra hint paragraphs increase overload.
