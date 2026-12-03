# Scale plan: stop reading every event

Status: **approved, in progress** (2026-12-02). Owner decisions are in section 6.
Inventories this plan is based on: [inventory-website.md](inventory-website.md) (every route a
page calls) and [inventory-tools.md](inventory-tools.md) (every NutBot / MCP tool, exports and the
worker). Both were read from the code on top of `perf/compact-facts`.

## 1. Why

### The pattern behind every slowdown so far

Most pages and tools answer by loading the events of every player in a date range (often their
whole history) and replaying them in Python. The cost of a page therefore grows with **all data
ever collected**, not with the size of the answer. Each fix so far (facts columns, hourly rows,
integer times, parallel level scans) made one replay cheaper, but the number of replays keeps
growing, so the next week of data breaks something else.

### The incident that started this plan

On a production server, the biggest game's database was 14 GB with a **31 GB write-ahead log
(WAL)** beside it. The main file had not been written for about 34 hours. Pages and MCP calls on
that game were slow or failed.

- SQLite can only empty the WAL when no read is open on an old snapshot. A main file not written
  for 34 hours means some read held one snapshot that whole time. A busy worker plus pages also
  starve the reset even when each read is short.
- `storage.connect` already sets `journal_size_limit` (64 MB), but SQLite applies it only after a
  reset, which never came.
- Suspects, not yet confirmed (see 0.1):
  - a NutBot tool thread that kept running after NutBot's 300 s stop (NutBot has no read budget,
    and pure Python can't be interrupted);
  - a stuck page read;
  - the worker's backfill of the hourly and session rows (shipped 2026-11-30). It rewrites
    sessions in 200k-fact turns back to back, which matches a worker busy for 36 hours.
- Nothing warned before the disk filled. The cause was found by chance.

### How the big products avoid this

Firebase, GameAnalytics and similar products never replay a player for a dashboard. Each event
updates small running summaries once, when it arrives (or shortly after). Pages read the summaries.
Raw events are kept for a limited window and then archived. Free-form questions over raw history
are limited (sampled, a short window, or a slow export job), never instant over all of it.

### The goal

The cost of every page and of most NutBot/MCP questions should depend on the number of players,
levels and days shown, **not** on how long a game has been collecting. The work that still reads
raw events is bounded by a kept window and a time limit, and says so when it can't answer.

## 2. What the inventory found (short)

Worst first. Full detail and file:function chains are in the two inventories.

| Area | How it reads today | Grows with |
|---|---|---|
| Levels page and the four level tools (`get_level_progress/detail/exits/features`), Level compare | every event of every active player **up to the range end**, replayed in Python (`journeys._scan_levels`); hard 400 at 5M rows | all history |
| Retention (`get_retention`, `compare_versions`) | every `session_start` ever, replayed per player | all history |
| Churn risk (page and tool) | all `session_start` history plus a full `events` scan; ignores dates | all history |
| Acquisition, LTV, Ad impact, Who stays | the cohort's whole history after first open, no end date | all history |
| Segments: install-source filters, Players chips, `segment` on 15 tools | `player IN (SELECT … WHERE name=?)` over all history; there is **no index on `name`**; also turns the hourly rows off | all history |
| Players with search, rules, metrics, value sorts, chips; `find_players` with conditions or undeclared sorts | per-event `SessionState` in Python, sometimes all history per player | range or all history |
| Sessions (page and `get_sessions`) | range ±1 day replayed in Python; `_delivery` reads raw JSON; does not use `activity_sessions` | range |
| Journeys, funnel (`get_journeys`, `list_journey_players`, `run_funnel`) | **raw `events` JSON**, not facts | range |
| `compare_player_groups`, `POST /insights/player-groups` | per-player replay plus all-history first-seen | all history |
| Ads (about 6 scans per page), Performance, Level difficulty, Catalog | range scans of every event to find one name (no `name` index); Catalog explodes every param | range |
| Several page-open reads: chip options, group counts, `/events/detail`, `/mappings`, `/versions`, `/environment-fixes` (raw JSON, uncached), `/overview?totals=true` | all-history scans | all history |
| `compare_versions` | about 18 scans in one call, including all-history retention | all history |

Already fast: Overview, filter menus, Events, the Games list (hourly rows) and the default Players
table (session rows). One player's raw events (an index lookup) is cheap too.

Other facts that shape the plan:

- **Prepared answers are off by default** (`AVN_ANALYTICS_READ_MODE=facts`). The `views.py`
  pipeline runs only in `prepared` mode, and covers four kinds only.
- `event_stats` is not used by `list_events` or `get_game_setup`, even though it holds exactly that.
- Limits:
  - MCP: 60 calls a minute per key; one query at a time per process; 120 s read budget (stops SQL,
    not Python); results cut at 14,000 characters.
  - NutBot: 40 tool calls and 300 s per answer, **no read budget**, and the tool thread keeps
    running after the stop.
- Usage recording:
  - NutBot keeps the tool name, a trimmed input and output, and the time per call.
  - MCP keeps only a call count per key.
  - Website pages keep nothing.

## 3. Design rules (apply to every workstream)

1. **Summaries are kept by facts `id`, like `activity.py` and `event_stats.py`.** Every summary has:
   - a `through` cursor and a live tail of newer facts, so reads stay exact;
   - its own `VERSION`;
   - stale-marking on facts DELETE/UPDATE;
   - a rebuild when the facts layout changes.

   Never bump the facts `SCHEMA_VERSION` for a summary. Ingest stays a single insert, and the
   worker does the summary work afterwards.
2. **Store what was sent, interpret when read.**
   - Summaries keep event names, `LEVEL_NUMBER`, `STATE` text, version and build as sent.
   - Level mappings, Event setup, the dictionary and test-build exclusions are applied by the read.
   - Changing a mapping must never require a rebuild. This matters more once raw events are
     deleted (rule 8).
3. **Late events.**
   - Summaries follow arrival order (facts `id`), not event time. An offline phone sending week-old
     events updates old buckets correctly.
   - Anything replayed per session or per attempt is redone from that unit's facts when a late
     fact touches it, as `activity_sessions` already does.
4. **Exact or not used.** A read uses a summary only when it gives exactly what reading every fact
   would give; otherwise it falls back to the bounded live path. Each summary gets a parity test
   against the live path, like `tests/test_activity.py` and `tests/test_player_rollup.py`.
5. **Distinct counts come from per-player rows, never from adding up distinct counts of buckets.**
6. **Bounded worker turns, taken in turn by game.**
   - No single transaction or read lasts more than about a second.
   - The worker leaves a short idle gap between turns so the WAL can reset.
   - One huge game can't starve the others.
7. **Same player identity rule as today** (`player` column in facts). Summaries never invent their
   own.
8. **Raw events become a window, not the only copy of history.**
   - Before any raw event is deleted it goes to a compressed archive.
   - Summaries are versioned so they can be rebuilt from the archive.
   - Retention is decided by server receive time (`server_ts`), never device time.
9. **Every free-form path is bounded.** It gets a time budget (Python included), reads at most the
   kept window, and gives an honest "narrow the range" answer instead of hanging.
10. **Every new summary and every read that still falls back to raw facts is visible** in the usage
    log (WS2). The log shows what is left to fix.

## 4. Workstreams

Each workstream is its own branch with its own tests, and merges into the integration branch
`scale/main` (section 5). "Serves" lists what moves off per-player replay.

### WS0: Diagnose and stop the WAL growth (first, small)

**Why:** the incident. Without this, the rest can't be checked on the real server.

0.1 **Diagnosis on the server (owner, read-only).** This is not code.
- Settings → Processing (or `analytics_worker_status.job`) shows what the worker is doing.
- `ls -l` on the game's `-wal` and main file shows their sizes and times.
- Look for processes holding the file open with `/proc/*/fd`.
- `py-spy dump` of the admin and worker processes shows a long-running NutBot tool or page read.

Then run the WAL checkpoint described in the incident thread.

0.2 **Code:**
- **Checkpoint guard in the worker.** Every N minutes, or when a game's WAL is over a threshold
  (`AVN_WAL_CHECKPOINT_MB`, default 256), the worker:
  - pauses its own reads of that game;
  - runs `PRAGMA wal_checkpoint(RESTART)` with a short busy timeout, then `TRUNCATE` when that
    succeeds;
  - logs the result.
- **A rest between worker turns.** After each bounded turn the worker sleeps a little (about
  50–200 ms) so readers drain and a checkpoint can reset the log.
- **A read budget for NutBot tools,** the same one MCP and pages have
  (`AVN_READ_DEADLINE_SECONDS`).
  - A tool that has passed its budget stops at the next check in its Python loops: add
    `readbudget.check()` calls in the replay loops (`journeys`, `stories`, `insights` session
    loops, `separators`).
  - The tool thread can't outlive the answer.
- **Pure-Python replays check the budget,** so MCP calls stop too.
- **Long-read logging:** any game connection open longer than 60 s logs what opened it (route or
  tool) with a stack summary, once.

Tests:
- A reader held past the guard doesn't break ingest.
- A checkpoint gets through after the rest.
- A NutBot tool stops at its budget.

### WS1: Database health (Status page)

**Why:** see trouble coming. The incident was found by chance.

- **Registry table `db_health`:** one row per game per day (`date`, `game_id`, file bytes, WAL
  bytes, free pages, events, facts, events today, oldest/newest `server_ts`, summary lag in facts
  for each summary table, last full checkpoint time). There's also a live read for "now".
  - File sizes come from `stat` and are instant.
  - Counts come from `max(id)` and the summaries.
  - The per-table split (`dbstat`) reads the whole file, so the worker computes it once a day in
    small steps and keeps the result.
- **Server:** disk free and total (`shutil.disk_usage` on the data dir), memory (`/proc/meminfo`),
  load, and worker state (current job and how long it has been running).
- **Days until full:** at the last 7 days' growth rate.
- **Warnings** (shown on Status and as a chip on the Games list; thresholds are env vars with
  defaults):
  - WAL over 1 GB;
  - free disk under 15%;
  - a summary more than 30 minutes behind;
  - a connection open longer than 5 minutes (from WS0's logging);
  - a game growing faster than retention can remove.

  Shown only when the page is opened. No cron jobs or timers; the worker writes the daily row.
- **Status page section "Databases":**
  - a table of games by size: file, WAL, free space, events a day, days of data, growth;
  - one-line warnings above it;
  - a trend sparkline per game from the daily rows.

  Built with the UI rules: `ui-review` skill, three widths, `ux-audit`.
- **Owner only.** It shows every game.

### WS2: Usage analytics ("analytics for the analytics")

**Why:**
- See how the tool is used: by which person, MCP key or NutBot, on which game, for which page or
  tool, how fast, and how it ended.
- It also ranks what to move onto summaries next.

- **Registry table `usage_log`**, one row per read request:
  - `at`, `surface` (`page` | `nutbot` | `mcp` | `export`), `actor` (account email, MCP key name,
    or NutBot plus account), `game_id`, `what` (route template or tool name);
  - `shape`: JSON with the range length in days, the filter names used, whether there's a segment,
    and the search kind. **Never** player IDs, filter values or question text;
  - `ms`, `rows_read` (from the read budget's VM-step counter when available), `outcome` (`ok`,
    `timeout`, `too_many`, `error`), and `source` (`summary`, `prepared`, `cache`, `facts`,
    `raw`).
- **Where it's recorded:**
  - one ASGI middleware next to `readbudget` for pages and MCP;
  - the NutBot tool runner for NutBot calls;
  - `source` is set by the read helpers (a context variable, like the read budget).
- **Writes are buffered** in memory and flushed in one transaction every few seconds. They go to
  the registry only, never a game database.
- **Kept 45 days** in detail (`AVN_USAGE_DAYS`, default 45), then rolled into `usage_daily` (game, surface,
  what, source, outcome → count, total ms, p95 ms).
- **Usage page (owner only):**
  - most-used games, pages and tools;
  - people versus NutBot versus MCP;
  - slowest and failing questions per game;
  - which questions still read raw facts.

  UI rules as in WS1.
- **Privacy:** it records who looked at which game. Owner only, documented in the README.

### WS3: Summary foundation (shared, before WS4–WS7)

**Why:** four summaries in parallel must not each reinvent cursors, stale triggers, rebuild
detection and live-tail reads. This is the contract the parallel work builds on.

- Extract the pattern from `activity.py` / `event_stats.py` into `avn_analytics/summaries.py`:
  - a `Summary` description (name, `VERSION`, tables, `add(connection, low_id, high_id)`, and the
    optional per-unit "redo" for sessions and attempts);
  - shared `install / refresh / current / behind / catch_up / reset`, stale triggers, and meta;
  - a `through`-plus-live-tail read helper that runs in one snapshot (the race fix from
    `insights._scope_rollup`).
- Move `activity` and `event_stats` onto it with no behaviour change; their parity tests stay
  green.
- The worker runs every registered summary's `catch_up` in its bounded turn, in turn by game
  (rule 6).
- **Add the `(name, client_us)` index?** No, not in WS3.
  - On a large game, building an index takes a long write lock.
  - The summaries below remove most name-filtered range scans.
  - Revisit with the next facts layout migration, which already builds a new table in the
    background.

### WS4: Level attempts (worst pain)

**Table `level_attempts`:** one row per (player, attempt), with:
- `level_number` as sent, plus `level_name` and the raw `STATE` sequence summary;
- start and end `client_us`, outcome text as sent, `seconds`, moves, boosters and ads counts;
- the exit reason (from `level_exits`), version, build, platform, country and environment;
- `session_id`, and the attempt ordinal per player and level.

The rows are produced by the same per-player level state machine as `journeys.player_levels`,
moved into a function that takes one player's facts from a starting point, so the summary and the
live path share code.

- **Late facts:** when new facts touch a player, redo that player's attempts from the player's
  earliest affected attempt, never the whole history (rule 3).
- **Interpretation at read time** (rule 2): level mappings and the dictionary are applied when
  reading.
- **Serves:**
  - Levels page, `/levels/features`, `/levels/players`, Level compare and difficulty;
  - `get_level_progress`, `get_level_detail`, `get_exits`, `get_level_features`,
    `get_level_attempts`, `get_level_designs`, `get_level_outliers`, `get_where_it_breaks`;
  - the prepared Levels view becomes unnecessary.
- **Done when:**
  - parity tests show answers identical to today's `journeys` path across ranges, filters, offsets
    and late events;
  - the benchmark game's Levels page is at least 10× faster over 60 days;
  - the 5M-row 400 error is no longer reachable from these pages.

### WS5: Players (lifetime rows per player)

**Table `player_summary`:** one row per player, with:
- first and last seen (client and server time), first version, build, country and platform;
- install source and campaign (from `ATTRIBUTION_ANALYSIS` / install records, as sent);
- sessions, active days, highest level, revenue (ads and IAP, USD) and ad counts.

**Table `player_days`:** one row per (player, UTC day), with sessions, events, seconds and revenue.

- **Serves:**
  - Retention, churn risk, Acquisition and cohorts, LTV, Ad impact, Who stays;
  - the install-source **segments** (a `player IN (SELECT player FROM player_summary WHERE …)`
    instead of the all-history subquery), Players chips and chip options, group counts;
  - `find_players` sorts, `compare_cohorts`, `compare_player_groups` first-seen.
- **Done when:**
  - parity tests pass against today's paths;
  - retention and churn no longer read all `session_start` history.
- **Viewer time zone:**
  - Day buckets are UTC.
  - Pages that need local days in a whole-hour zone keep a live path for the edge hours, as the
    hourly rows do.
  - Retention in a non-UTC zone must be checked against today's answer and documented if it needs
    the live path.

### WS6: Player-day event counts (most custom questions)

**Table `player_day_events`:** one row per (player, UTC day, event name, selected key params),
with the count, sum of chosen numeric params, version and build.

- **Selected params:**
  - a fixed built-in list first: `STATE` for `*_ANALYSIS` events, `PLACEMENT`, `NETWORK`,
    `AD_TYPE`, `ITEM`, `CURRENCY`;
  - extended per game later from Event setup.
- **Serves:**
  - Ads (revenue, health, serving), Economy, Store, Onboarding, Performance, Catalog counts;
  - `count_events` when its parameter tests and groupings are over kept params and whole days;
  - `compare_segments`, the event-based segments, and most of `compare_versions`.
- **Falls back to the bounded live path** (WS8) when a question uses an unkept parameter or
  sub-day order. That fallback is recorded in the usage log.

### WS7: Move the stragglers off raw JSON

- Sessions (page and `get_sessions`) read `activity_sessions` plus the live tail.
- Journeys and funnel read facts, not raw `events`, and are bounded by the range.
- `/environment-fixes`, `/versions`, `/mappings` and `/events/detail` per-version read
  `event_stats` or the hourly rows.
- `list_events` and `get_game_setup` read `event_stats`.
- `/overview?totals=true` reads the hourly rows' `sum(events)` instead of `count(*) FROM events`.

### WS8: The bounded fallback (tier 3)

- One helper for "this needs ordered raw facts". It:
  - clamps the range to the kept window (WS9);
  - runs under the read budget, Python included;
  - returns `{"available": false, "reason": "narrow the range"}`-style answers that NutBot and MCP
    pass on in words.
- Tools that stay here: `run_funnel`, `get_journeys`, `list_journey_players`, `get_behaviour`,
  `count_events` on unkept params, `find_players` with free-form conditions, and the player raw
  events (single player, already cheap).
- Fix the silent biases:
  - `compare_cohorts` / `compare_player` use only the top 500 players by events;
  - `get_behaviour` keeps the first 300k rows by player id.

  Either say so in the result, or sample randomly with a stated sample size.

### WS9: Archive, retention, incremental vacuum (owner decisions first; not tonight)

- **Archive:** before deleting, write raw events older than the window to compressed Parquet
  (the export code already writes Parquet) in `AVN_ARCHIVE_DIR`, one file per game per month,
  verified by row count and a checksum before any delete.
- **Retention:** `AVN_RAW_RETENTION_DAYS` (off by default; per-game override in Game settings).
  - Delete by `server_ts`, in short rowid windows like `cleanup.py`.
  - Summaries are never deleted by retention.
- **Space back without a full VACUUM:** a one-time owner command switches each game to
  `auto_vacuum=INCREMENTAL` (needs one VACUUM, so it needs free disk the size of the game). After
  that, retention calls `PRAGMA incremental_vacuum(N)` in small steps.
- **What needs raw events older than the window:** a player's Raw events tab and exports. Both
  read the archive.
- **Rebuilding a summary** (a `VERSION` bump) reads the archive for old months.

## 5. How the work runs (multi-agent)

### Branches

- Base: `perf/compact-facts` (checked, unmerged).
- `scale/main` is the integration branch made from it. Every workstream branches from
  `scale/main` and merges back only after review and a green `scripts/check.sh`.
- Nothing is pushed. The owner reviews `scale/main` and decides what goes to `main`.
- Each agent works in its own git worktree under `~/dev/` (T3 `isolation: worktree`), never in the
  deploy checkout.

### Roles and allowances (owner, 2026-12-02)

Spend in this order: **Codex** (use freely), then the **personal Claude** account (may be used
up), and the **work Claude** account only as a fallback when both are exhausted. The manager
(this Opus session) runs on the work account, so it stays lean: it reads diffs and reports, not
whole files.

| Role | Runs on |
|---|---|
| Manager | Opus, work account (unavoidable; kept lean) |
| All implementation | Codex `gpt-6.2-sol`, high effort |
| Reviews of Codex branches | Sonnet on the personal account; Codex (medium, fresh agent) when it is out |
| Fallback for anything | Sonnet on the work account |

**When Codex runs out:** don't wait for its reset; move the stopped jobs to Sonnet on the personal account, continuing from their branches.

**Stop:** when the owner says stop, the manager cancels every running agent and starts no new
ones. Branches keep their committed work (agents commit at each milestone) and the run log says
where each workstream stopped. "Resume" restarts from there.

### Waves

At most **3 agents at once.** The server rule is 2 (16 GB RAM, and every `check.sh` builds the web
app and runs about 800 tests); a Codex child counts.

1. **Wave 1:**
   - WS0 code (Sonnet);
   - WS3 foundation (manager);
   - WS2 usage log, backend first (Codex).
2. **Wave 2,** once WS3 is merged:
   - WS4 level attempts (Codex);
   - WS1 health page (Sonnet).
3. **Wave 3:**
   - WS5 players (Codex);
   - WS7 stragglers (Sonnet).
4. **Wave 4:** WS6 player-day counts and WS8 bounded fallback.
5. **Not tonight:** WS9, which needs the owner's decisions below.

**Realistic expectation for one night:** waves 1–2 done and merged, wave 3 started. WS4 to WS6 are
each one to two days of careful parity work. Correct answers come before speed: a branch that
can't show parity doesn't merge.

### Gates for every branch

1. `scripts/check.sh` green in its worktree.
2. New behaviour has tests; summary work has a parity test against the live path.
3. A review by the other provider, with every finding fixed or answered.
4. For UI: the `ui-review` checklist, with the screens and widths named.
5. Measured on the synthetic benchmark (`scripts/benchmark.py`, scratch dir only) before and after.
6. Docs updated (`AGENTS.md`, `docs/`, README configuration table for new env vars).

### Run log

The manager keeps `docs/scale/RUNLOG.md` on `scale/main`: what started, merged and failed, with
measurements, so the morning review starts there.

## 6. Owner decisions (2026-12-02)

1. Base: `perf/compact-facts`. `scale/main` starts from it.
2. Parallel agents: no fixed cap; the manager keeps the machine usable (section 5).
3. Usage log: admin only; details kept **45 days** (`AVN_USAGE_DAYS=45`), then daily totals.
4. Prepared answers: retire the `prepared` read mode and `views.py` / `analytics_views*` once WS4
   and WS5 serve Levels and Players, and **remove everything else deprecated** on the way (WS10).
5. The production WAL is fixed now, in parallel (an ops task, not code).
6. Retention length and archive location: still open; only WS9 needs them.

### WS10: Remove what is deprecated

After WS4 and WS5 merge:
- remove the `prepared` read mode, `views.py`, `materialize`'s view refresh, `parallel_levels.py`
  if nothing else uses it, the `analytics_views` / `_parts` / `_queue` / `analytics_level_staging`
  tables (dropped in a bounded step on upgrade) and their settings (`AVN_ANALYTICS_*` that only
  served them), with README / `.env.example` / `compose.yaml` updated;
- remove routes with no caller that the summaries replaced, and the `legacy` read mode if no path
  still needs it;
- every removal is proven unused first (grep, tests, the web build), and listed in the run log.

## 7. Risks and rollback

- **Summaries can be wrong in subtle ways.** Parity tests and rule 4 (exact or not used) handle
  this. Each summary also has an env switch to turn it off, like `AVN_ACTIVITY_ROLLUP`.
- **The first backfill on a big game is heavy.** It runs in bounded worker turns with the WS0
  rests. WS1 shows how far behind it is. Nothing reads a summary until it has caught up past its
  rows.
- **Disk:** new summaries are much smaller than facts, but WS1 must show their size before a
  deploy. Check free disk before deploying, as with the facts migration.
- **Rollback:** every summary is derived and has its own `VERSION`. An older release ignores the
  tables, so rolling back never touches raw events or facts.
