# AGENTS.md

Guidance for AI coding agents (Claude Code, Codex, ...) working in this repo.
`CLAUDE.md` is a symlink to this file.

## What this is

AVN Analytics: a self-hosted event analytics pipeline for Unity games.
FastAPI + SQLite (one database per game), a Unity SDK, a private admin
website with dashboards, and agent-friendly exports. See `README.md` for the
full picture; `DEPLOYMENT.md` for self-hosting.

## Layout

- `avn_analytics/api.py` — app factories: `create_ingest_app` (public, `POST /v1/events`) and `create_admin_app` (private website + admin API)
- `avn_analytics/storage.py` — SQLite storage, one DB per game plus `registry.sqlite3`
- `avn_analytics/insights.py`, `journeys.py`, `stories.py`, `rules.py` — dashboard computations
- `avn_analytics/analytics.py` — analytics facts: plain per-event columns beside the raw events, written by a trigger on `events` and backfilled/verified in short steps (`python -m avn_analytics.analytics status|prepare`). Derived only: never change raw events from here
- `avn_analytics/readcache.py` — short-lived cache for the slow dashboard reads (`AVN_READ_CACHE_SECONDS`). Slow reads that count events should read them once (`insights.scope_events` copies the days and filters into a temporary table of plain columns) rather than re-deriving each value from the JSON for every count
- `avn_analytics/event_stats.py` — all-time totals per event name and per parameter (and each name's distinct players), kept beside the facts and extended in short transactions by facts `id`; reads add the newer facts live, so they are exact. Anything that describes a game's whole history (Events, Event setup, Discovery, dictionary import) reads these instead of every event. Derived only, with its own `VERSION` (don't bump the facts `SCHEMA_VERSION` for it: that rebuilds every game's facts)
- `avn_analytics/activity.py` — per-hour activity rows (hour, event name, session, player, version, build, country, platform, reported environment → events, first/last time), kept by facts `id` like event_stats. `insights.scope_events(..., rollup=True)` reads them plus the newer facts live instead of every event, only when exact (`insights.rollup_through`: whole-hour bounds and offset, no segments); callers then count `sum(events)`, `min(first_ts)`, `max(last_ts)`, never `count(*)`. Overview, filter menus, Events and the Games list use it (`tests/test_activity.py` pins parity). Rows also keep `user_ids` (any user_id) and `level` (highest numeric LEVEL_NUMBER); `activity_sessions` keeps one row per (session, player) with its fact count, `seconds` and the inputs of `session_state.outcome` (never the status, which depends on the clock), redone from all the session's facts whenever facts are added to it. Players (`insights.player_table` / `_player_rollup`, and `players()` without search, conditions, metrics or value sorts) reads them: a kept session is used only when the read counts all its facts and none is newer, else it is replayed from its facts (`tests/test_player_rollup.py`). Derived only, own `VERSION` (never bump the facts `SCHEMA_VERSION` for it)
- `avn_analytics/storage_report.py` — (owner) `python -m avn_analytics.storage_report`: read-only per-game disk use; `--game ID --slim --compact --yes` slims older events and gives back free pages (VACUUM)
- Stored events: `events.payload` leaves out `event_id`, `name`, `client_ts`, `server_ts` (columns of the row; older rows still repeat them). Read a whole event with `storage.full_event(row)`, never `json.loads(payload)` alone; facts keep their `event_id` (unique) and the facts `SCHEMA_VERSION` stays 1 on purpose: bumping it makes every service drop and rebuild each game's facts at startup, which failed a live deploy (the other services give up after 5 s waiting for the lock)
- `avn_analytics/analytics.py` — stable per-event facts and resumable verification; raw events remain authoritative. Bump `SCHEMA_VERSION` when changing the extracted facts format.
- `avn_analytics/materialize.py` + `views.py` — worker lifecycle and exact prepared answers. Bump `views.VERSION` when changing reducer/interpretation semantics so old generations cannot be reused. Staging and publication must be fenced by source revisions, control cancellation and worker lease ownership.
- `avn_analytics/website.py` — serves the admin website: `index.html` for every page route and `/assets/*` from `avn_analytics/static/`, which is the **Vite build output of `web/`** (gitignored; `scripts/check.sh` and the Dockerfile build it)
- `web/` — the admin website source: React 18 + TypeScript + Vite on `@avn/ui` (the shared components from AVN-Style), TanStack Query / Router / Table / Virtual, Motion, Radix. `web/src/app/` (providers, router, shell, session), `web/src/api/` (request contract, query layer), `web/src/lib/` (pure helpers: formats, filters, conditions), `web/src/components/` (feedback, filters, date range, editors), `web/src/pages/` (one folder or file per page), `web/src/styles/` (CSS layers), `web/e2e/` (Playwright self-check). `web/PORTING.md` is the map
- `avn_analytics/exports.py` — export ZIPs (Parquet, JSONL, `events.md`, `ANALYSIS.md`)
- `avn_analytics/nutbot.py` — NutBot assistant: the tools (served to the agent over MCP at `/nutbot/mcp`), prompts and one answer's stream. `nutbot_acp.py` drives the agents (claude, codex, opencode) through their Agent Client Protocol adapters with only this app's tools; `nutbot_chats.py` keeps every chat and the usage ledger in the registry; `nutbot_limits.py` reads the agents' allowance windows; `nutbot_tools.py` (player, level, cohort and behaviour tools), `nutbot_proposals.py` (cards for the pages), `nutbot_groups.py` (player-group comparisons) and `nutbot_reports.py` (saved findings) hold the rest of the tools, `nutbot_commands.py` the slash skills; `nutbot_skills/` holds the analysis guidance put in the system prompt. Adapters are pinned in `deploy/nutbot/package.json` and built into the image
- `avn_analytics/mcp_server.py` + `mcp_keys.py` + `mcp_protocol.py` — the read-only MCP server for outside agents (`POST /mcp`): an admin-made key per person/app, scoped to workspaces and games; `READ_ONLY_TOOLS` is the whole callable surface (a NutBot tool is not served unless it is named there and only reads); `mcp_protocol.py` is the JSON-RPC handling NutBot's own MCP endpoint shares
- Read tools for the extra events some games send (`AD_ANALYSIS` Revenue/Blocked, `AD_HEALTH_ANALYSIS`, `ATTRIBUTION_ANALYSIS`, previous-exit reasons on `APP_ANALYSIS` Launch): `ads.py` (revenue, ad-network health, serving, impact), `acquisition.py` (installs and player value by attribution source), `stability.py`, `systems.py` (economy, power-ups, onboarding, store), `level_attempts.py` (attempts and level designs, joined by `ATTEMPT_ID`), `player_tools.py` (profile, raw events), `counting.py` (`count_events`, the escape hatch), `compare.py` (two versions), `game_setup.py` (setup, data health, guide). Each tool module has a `nutbot_*.py` twin holding the tool schemas and handlers (`nutbot_ads`, `nutbot_acquisition`, `nutbot_systems`, `nutbot_playertools`, `nutbot_extras`). They say "this game doesn't send X" (`available: false`) instead of returning zeros, and money is USD.
- `avn_analytics/costs.py` — campaign cost per day from `AVN_COST_API_URL` (asked at most every 3 h per game, kept in the registry), each game's cost app ID and return goals (per game, overridable per campaign). `acquisition_report.py` builds the Acquisition page from it (cost per install = cost ÷ the cost service's installs; return = revenue per player seen here ÷ that; updaters left out)
- `avn_analytics/player_chips.py` — Players-page groups: each chip becomes a segment condition (`segments.clause` handles event, aggregate and player-list conditions), sent as the `player_group` filter; also the chip options and the per-row campaign/earned/cost/paid-back values. Saved chip groups live in the group library as kind `players` (Levels' comparisons are `groups`/`check`; `list_items` returns those unless asked for `players`)
- `avn_analytics/segments.py` — the `segment` argument (players with/without an event or parameter value, install-source words). `insights.where` applies `filters["segments"]`, but code that doesn't go through `where` ignores it, so a tool offers `segment` only if every event read goes through `where` (tests/test_acquisition.py pins which tools do)
- `avn_analytics/skill/` — the analysis skill shipped inside exports
- `avn_analytics/avn_events_standard.py` + `avn_analytics/avn_events_standard/` — the AVN events standard: one Markdown file (built in, or uploaded per workspace) and the setup prompt; never used to check games, only to fill in `LEVEL_ANALYSIS` level mappings once
- `avn_analytics/sdk/` — the built Unity SDK package (`AVNAnalytics.unitypackage`, made in Unity; the C# source is not kept in this repo)
- `tests/` — pytest suite. `tests/reference/` is a frozen copy of the dashboard queries from before the analytics pipeline work; `tests/parity.py` asks it and the current code the same questions (`tests/test_parity.py`), and `tests/synthetic.py` generates the deterministic games both it and `scripts/benchmark.py` use

## Commands

```bash
scripts/setup.sh   # create .venv, install Python deps and `npm ci` in web/ (run once per checkout/worktree; needs Node 20+)
scripts/check.sh   # web typecheck + Vitest + build, then ruff check + ruff format --check + pytest — must pass before you finish
scripts/dev.sh     # admin website on 127.0.0.1:${PORT:-8201} with a throwaway ./data (serves the last web build)
cd web && npm run dev   # live-reloading website on 127.0.0.1:5190, proxying /v1 to the server above
cd web && npm run e2e   # Playwright screenshot self-check at three widths (needs scripts/dev.sh running)
scripts/release.sh # (owner) run the gate, tag main vX.Y.Z, push
scripts/deploy.sh  # (owner) deploy the newest tag on the server, health-checked, auto-rollback
docker compose exec -T admin python - < scripts/measure_speed.py  # (owner) read-only: events per game and how long each page takes
scripts/benchmark.py generate|measure|ingest|plans|compare --dir <scratch dir>  # synthetic benchmark (never a real data dir)
scripts/nutbot_questions.py [--json out.json]  # can NutBot's tools answer real questions: checked against raw events of a synthetic game, spends no allowance
docker compose exec -T admin python - < scripts/nutbot_usage.py  # (owner) read-only: which tools real answers used, totals only
```

The app refuses to run on SQLite older than 3.51.3 (WAL-reset fix). When the
system library is older, `setup.sh` builds the pinned version into
`~/.cache/avn-analytics/` and the scripts put it on `LD_LIBRARY_PATH`. So run
tests through `scripts/check.sh` (or `. scripts/_env.sh` first); a bare
`.venv/bin/python -m pytest` can fail with "Use SQLite 3.51.3+".

## Rules

- Run `scripts/check.sh` before saying you are done, and fix what it reports. A change is not finished while it fails.
- Behaviour changes need tests in `tests/`. Bug fixes get a test that fails without the fix.
- Ruff: line length 100, rules E/F/I/UP/B (see `pyproject.toml`). Format with `.venv/bin/ruff format`.
- New configuration goes through environment variables, documented in `.env.example` and the Configuration table in `README.md`.
- Never commit `.env`, anything under `data/`, API keys or tokens. Never read or modify real data directories.
- Keep the repo generic: no hostnames, IPs, domains or personal deployment details. Per-server settings live outside git (`.env`, `compose.override.yaml`, both gitignored; commit only the `*.example`).
- Releases and deploys are the owner's job: `scripts/release.sh` tags and pushes, `scripts/deploy.sh` updates the server. Agents never run them.
- UX: the rules are `.claude/skills/ux-audit/rules.md` (every rule has a check). Read them before changing UI. Do **not** use the `avn-design` / `avn-ux` skills on this project; where the notes below conflict with rules.md, rules.md wins.
  - Stack (from `ux/references/stack.md`): React 18 + TypeScript (strict) + Vite, plain CSS, Motion (`motion/react`), `@avn/ui` for every shared component (shell, nav, drawer, dialogs, pickers, toasts, command palette, tags, KPIs, charts, rule editor, highlights, NutBot panel), TanStack Query for server data, TanStack Router for routes and URL state, TanStack Table/Virtual for dense tables, Radix through `@avn/ui`, Vitest + Testing Library for tests, Playwright for the three-width screenshot check. No CSS-in-JS. shadcn/ui (with Tailwind) is the chosen direction for new components; the migration plan is not settled yet.
  - `@avn/ui` is vendored as a tarball in `web/vendor/` (it is not on npm). To update it: clone AVN-Style, `npm install && npm run build`, `cd packages/ui && npm pack`, copy the `.tgz` over and `npm install` in `web/`.
  - Colours, fonts and shapes come only from the contract roles (`--bg`, `--panel`, `--text`, `--accent`, ...) loaded from `@avn/ui/css/avn-family/tokens.css`; app CSS lives in `web/src/styles/` (`legacy.css` = the pre-React page rules, `pages.css`, `shell.css`, `briefing.css`, `flavour.css`, `app.css` for new rules) and uses roles only. Fonts are self-hosted in `web/public/fonts/` because the Content-Security-Policy only allows this origin; the CSP also forbids inline `<script>`/`<style>`/`style=""` in markup (React's `style={{}}` props are set through the CSSOM and are fine).
  - Data: `useRead` (reads, shared cache, previous answer shown while a new one loads) and `write` (any change; clears the cache) in `web/src/api/`; never `fetch` directly except for binary downloads. Loading, errors, empty states, toasts (Undo for reversible actions), typed-name confirmations and definitions are in `web/src/components/feedback.tsx`. Animation goes through `motion/react` or `@avn/ui` components, opacity and transform only, once, honouring reduced motion.
  - A page follows one pattern from the skill (briefing overview, list, settings, ...): summary before detail, one accent-filled button per area, every state has a word, three widths (wide, rail, phone tab bar), dark and light, two palettes checked (`npm run e2e` takes the screenshots).
  - Pure browser logic that must agree with the server (`web/src/lib/conditions.ts`, `player-events.ts`) is written in erasable TypeScript so `tests/test_conditions.py` and `tests/test_player_events.py` can run it directly with Node.
- Conditions and filters have one home each. Dashboard filters: `FilterBar`/`useFilters` (`components/Filters.tsx`) with `filterQuery`/`filterBody` (`lib/filters.ts`), on every page that reads events. Event rules (an event, optionally with a parameter test): the comparisons live in `lib/conditions.ts` (`RULE_OPS`, `CONDITION_OPS`) and `models.py` (`RuleOp`, `ConditionOp`); the editor is `RuleFields`/`RuleList` in `components/EventRule.tsx` (funnel steps, player rules and columns, group behaviours/outcomes/exclusions) and `ConditionEditor` for highlight trees. Don't write another operator list or event/parameter/value row; extend these. Server-side matching is in `insights.matches`, `rules.py` and `conditions.py`; `tests/test_rule_parity.py` pins where they agree and where they differ.
- Raw events are kept indefinitely and SQLite may hold committed data in `-wal` files: never "clean up" data files as part of a change.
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
