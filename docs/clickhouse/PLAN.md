# Moving AVN Analytics to ClickHouse

Status: **v0.2.0 cutover implemented (2026-12-07)**. Phases 5–7 are complete in code; the owner performs the production copy, verification and file removal described in DEPLOYMENT.md. Earlier phases below retain the migration history; the released app has no store switches or migration commands. Remote Config and experiments are outside this base.

Owner decisions this plan follows:

- ClickHouse is the database. No DuckDB, no side-by-side engine comparison.
- It is a full move: SQLite goes away for event data, the derived summaries and the app's own
  records. No SQLite fallback, no rollback path and no backup copies are kept after cutover.
- ClickHouse runs **without RAM/CPU caps** at first. After it has run on real traffic for a while we
  read what it actually uses and set the caps from that (phase 8).

Plain-language version for non-technical readers: `docs/clickhouse/EXPLAINER.md`.

---

## 1. Why

### What is slow, measured

From the server's own request log (`usage_log`) and direct timing on the production box, Dec 2026:

| Read | Time |
|---|---|
| Games list totals (`/v1/overview`) | 95–180 s, every load |
| Biggest game, 7 days, newest build: Overview, Sessions, Performance, Churn risk | > 300 s (time limit hit, never cached) |
| Same game: Ad revenue / Levels / Content / Level difficulty / Players | 155 / 138 / 137 / 74 / 63 s first load |
| Same game: Events / Retention / Acquisition / filter menus | 20–30 s |
| Second load of a page that did finish | ~0 s (short-lived cache) |

The machine is not short of CPU or memory: since boot the CPU averaged 18 % busy and 68 % idle,
5 GB of RAM stayed available. The disk is the limit: busy 51 % of all time, and for 15.5 % of all
time every process was stalled waiting for it. Nearly all of that disk traffic is this app.

### Why fixes keep coming back

Events live in SQLite, one row per event, with the parameters as JSON, one file per game
(49 GB for about 22 million events). Any question about "the events in this range" makes SQLite
jump around the disk fetching rows one by one, which is what a slow SSD is worst at, and then
Python replays them.

Every speed fix so far added a pre-computed summary for one family of questions (`activity`,
`event_stats`, `event_days`, `player_lifetime`, `level_rows`, prepared views, the read cache,
the read budget). Each one is exact only for the query shapes it was built for; everything else
(another filter, a new page, a non-whole-hour range, a segment) falls back to the raw path and
takes minutes. Each summary also brings its own version, triggers, worker catch-up, staleness
rules and parity tests. That is the maintenance treadmill.

### What changes with ClickHouse

ClickHouse is a column store built for exactly this workload (event analytics; it is what
PostHog, Plausible and many game-analytics backends run on). It keeps each field in its own
compressed column and scans only the columns a question needs, in long sequential reads, using
all CPU cores. At our size (tens of millions of events, a few GB compressed) a full scan of a
game's history is expected to take well under a second.

So the rule becomes: **pages ask ClickHouse directly; no summary is built unless a measured
need says so.** That removes most of the summary machinery instead of adding to it.

---

## 2. Target architecture

```
Unity SDK ──POST /v1/events──▶ ingest app ──insert (async, waits for flush)──▶ ClickHouse
                                                                                  ▲   ▲
website / NutBot / MCP ──▶ admin app ──SQL (read-only user, time + memory limits)─┘   │
                                    └─writes (app records, single writer per table)───┘
worker: planner, experiments, audiences, campaign costs, health sampling (no event summaries)
```

- One ClickHouse server (official image, exact version and digest pinned) beside the three app
  containers. Data on the SSD in the app's data dir. Not published to the network: only the app
  containers reach it on the compose network.
- Python client: `clickhouse-connect` (official, HTTP), pinned.
- The SDK, the ingest API and the website's API contracts **do not change**. The website keeps
  calling the same routes and gets the same JSON. This is a backend move.

### 2.1 Event table

One table for all games (`game_id` first in the key) instead of one file per game.

```sql
CREATE TABLE events (
    game_id        UUID,
    event_id       String,
    name           LowCardinality(String),
    client_time    DateTime64(6, 'UTC'),
    server_time    DateTime64(6, 'UTC'),
    event_date     Date MATERIALIZED toDate(client_time),
    user_id        Nullable(String),
    device_id      Nullable(String),
    player         Nullable(String) MATERIALIZED coalesce(user_id, device_id),
    session_id     String,
    app_version    LowCardinality(String),
    build          LowCardinality(String),
    platform       LowCardinality(String),
    environment    LowCardinality(Nullable(String)),
    country        LowCardinality(Nullable(String)),
    standard       LowCardinality(Nullable(String)),
    standard_version Nullable(UInt32),
    params         Map(LowCardinality(String), String),   -- values as sent, as text
    raw            String CODEC(ZSTD(3)),                  -- the whole envelope as received
    client_ts_raw  Nullable(String),                       -- only when client_ts did not parse
    INDEX event_id_bf event_id TYPE bloom_filter GRANULARITY 4
)
ENGINE = ReplacingMergeTree
PARTITION BY toYYYYMM(least(greatest(event_date, toDate('2020-01-01')), toDate('2039-12-01')))
ORDER BY (game_id, event_date, player, client_time, event_id);
```

Choices and why:

- **ORDER BY (game, day, player, time, event_id).** Date ranges prune to the days asked for;
  inside a day each player's events are already in replay order `(client_time, event_id)`, which
  is the order every per-player computation (sessions, attempts, journeys) uses today.
- **Partition by month.** The same async insert flush can put several games in one part. Deleting
  a game moves only its rows to `deleted_game_events`.
  The partition month is clamped from January 2020 through December 2039 to bound partition churn
  from incorrect device clocks.
- **Parameters as `Map(String, String)` plus `raw`.** Values stay exactly as sent (today's rule:
  stored as sent, interpreted at read time). Hot parameters (`LEVEL_NUMBER`, `STATE`, `REVENUE`,
  `ATTEMPT_ID`, ...) get `MATERIALIZED` typed columns in phase 4 if a measured query needs them.
  `raw` replaces `storage.full_event`: raw-event views and exports read it.
- **Times as `DateTime64(6)`.** Today a time that is not in the server's own text form is kept as
  text and flags the game `irregular_times`. Here: parse with
  `parseDateTime64BestEffortOrNull`; if it fails, use the server time for `client_time`, keep the
  original in `client_ts_raw`, and count those rows on Data health. (Behaviour change, documented.)
- **Viewer time zone** stays a read-time offset: `toStartOfHour(client_time + INTERVAL offset MINUTE)`.

### 2.2 Duplicates (the SDK retries)

`event_id` must stay unique per game, as today. Two layers:

1. **Ingest drops known IDs** before inserting: one `SELECT event_id FROM events WHERE game_id=?
   AND event_date IN (...) AND event_id IN (...)` per batch (bloom filter index), plus
   de-duplication inside the batch.
2. **`ReplacingMergeTree`** removes any duplicate that still gets through (two identical retries
   racing). Until a background merge runs, a duplicate can be visible, so reads that must be exact
   use `FINAL` (cheap at our size; `do_not_merge_across_partitions_select_final=1`).

Rule that follows from this: **no materialized view may hold sums or counts of raw inserts**,
because a view sees an insert before de-duplication. A view may hold only duplicate-safe states
(`uniq`, `min`, `max`, `argMin`, `argMax`, `any`). Today no view is planned at all (see §1).

### 2.3 Read-time interpretation (unchanged semantics)

Dictionary mappings (canonical names, labels, hidden), environment fixes, test-environment
exclusion, session environments, segments and player groups all keep being applied **at read
time**, exactly as today, so editing them never rewrites events. They become small ClickHouse
tables joined (or ClickHouse dictionaries looked up) inside the query. One shared module builds
the WHERE clause, replacing `insights.where`, `segments.clause`, `conditions.py`, `rules.py`
matching and `insights.matches`.

### 2.4 Reads: limits instead of the read budget

Every page/tool query runs as a read-only ClickHouse user with `max_execution_time`,
`max_memory_usage` and `max_rows_to_read` settings and a `query_id`. A cancelled request sends
`KILL QUERY`. This replaces `readbudget.py`, `longreads.py`, `walguard.py`, the tier-3 size caps in
`bounded.py` and the process pool for scans. Tier-3 tools (free-form `find_players`,
`count_events`, `compare_cohorts`, journeys) keep their `{available: false, reason, hint}`
answer when a limit is hit, but the limits should almost never be hit now.

Python stays allowed **only on bounded results** (one player's events, top-N rows, a finished
aggregate). Never on "all events in a range". Per-player logic (`session_state.outcome`, level
attempt splitting, journeys, funnels) moves into SQL: window functions, `windowFunnel`,
`retention`, `sequenceMatch`, `groupArray` + array functions.

### 2.5 The app's own records (registry and per-game settings)

Owner decision: these move to ClickHouse too. They are small (the registry is 2.5 MB) but they
are edited, need unique names and sometimes change several things at once, which ClickHouse
does not do the way SQLite did. How we handle that:

| Need | How in ClickHouse |
|---|---|
| Edit / delete a row | `ReplacingMergeTree(version, is_deleted)` keyed by the row's ID; every write inserts a new version; reads use `FINAL` (tables are tiny) |
| Append-only logs (audit, NutBot messages, usage, Remote Config versions) | plain `MergeTree` |
| Counters (`ingest_tally`) | `SummingMergeTree` |
| Unique names, check-then-write | one **writer per table**: the admin app owns app records, the ingest app owns build manifests, the worker owns its own tables. The owner process holds an in-process lock per key while it checks and writes |
| "Several changes at once" (e.g. publish a Remote Config version + audit row) | ordered, idempotent writes: the record that makes the change visible is written last; a crash in between leaves an invisible draft, never a half-published one |
| Read your own write | control writes are synchronous inserts (never async), so the next read sees them |

Phase 1 inventories every transaction in `storage.py`, `auth.py`, `accounts`, `remote_config.py`,
`experiments.py`, `audiences.py`, `nutbot_chats.py`, `nutbot_agents.py`, `mcp_keys.py`,
`costs.py`, `usage.py`, `db_health.py` and records for each one how it maps to the table above.
API keys and secrets: key hashes only, as today; NutBot API keys stay in their 0600 file.

### 2.6 What is deleted

When the move is done these go away (code, settings, tests, docs):

- SQLite storage of events and facts: per-game `.sqlite3` files, `analytics.py` facts and layout
  migrations, `storage.full_event`, the SQLite version gate and the pinned SQLite build in
  `setup.sh`.
- All derived summaries: `summaries.py`, `activity.py`, `event_stats.py`, `event_days.py`,
  `player_lifetime.py` + `player_reads.py` (the readers become plain queries), `level_rows.py`,
  prepared views, most of `materialize.py`, `readcache.py` (keep only if a measured page needs it).
- Disk-pressure machinery: `walguard.py`, `longreads.py`, `readbudget.py`, `storage_report.py`
  (slimming/VACUUM), the scan process pool.
- Retention and archive: `retention.py`, `event_archive.py`, `archive_io.py`,
  `archive_rebuild.py` and the NFS archive gateway. ClickHouse compression makes keeping every
  raw event affordable again (see §7, decision 1).
- `tests/reference/`, `tests/parity.py`, `tests/summary_parity.py` and the per-summary parity
  tests, once the ClickHouse answers are pinned by their own tests (phase 7).
- Settings for all of the above (`AVN_EVENT_DAY_ROLLUP`, `AVN_PLAYER_ROLLUP`,
  `AVN_READ_CACHE_SECONDS`, `AVN_SCAN_PROCESSES`, `AVN_MAX_SCAN_EVENTS`, `AVN_RAW_RETENTION_DAYS`,
  `AVN_ARCHIVE_DIR`, `AVN_ANALYTICS_READ_MODE`, ...).

- The migration switches themselves (owner, 2026-12-07: no options left behind): `AVN_EVENTS_STORE`,
  `AVN_READS`, `AVN_RECORDS_STORE` and every `if settings.reads == ...` / SQLite branch they guard,
  the dual-write path, `ch/backfill.py`, `ch/copy_records.py`, `scripts/ch_compare.py`, the
  SQLite-vs-ClickHouse parity tests, `scripts/benchmark_clickhouse.py`, and every SQLite dependency
  (`sqlite3` use, the pinned SQLite build and its `LD_LIBRARY_PATH` setup, `SQLITE_TMPDIR`). After
  phase 7 the app has one storage path: ClickHouse.
- The old data on the server: per-game `.sqlite3` files (+ `-wal`/`-shm`), `registry.sqlite3`,
  `sqlite-tmp/`, `deleted/` (owner, 2026-12-07: no copy kept), removed by hand at cutover.

What stays: the ingest and admin APIs, the website, NutBot and its agents, the MCP server, Remote
Config / A-B tests / audiences / the planner (their storage moves), exports (now produced by
ClickHouse), usage analytics, the Unity SDK.

---

## 3. Phases

Each phase ends in a green `scripts/check.sh` and a branch for the owner to review and merge.
Releases and deploys stay the owner's job. Integration branch: `ch/main`; one branch per work
item off it.

### Phase 0 — Foundation (≈ 3–4 days)

- `compose.yaml`: `clickhouse` service, pinned image + digest, data volume on the app data dir,
  no ports published, health check, **no memory/CPU limits** (owner decision). Server config in
  `deploy/clickhouse/`:
  - listen on the compose network only;
  - users: `avn_app` (read/write, used by ingest/admin/worker) and `avn_read` (`readonly=1`,
    used for every page/tool query), passwords from `.env`;
  - system log tables (`query_log`, `trace_log`, `metric_log`, `part_log`, ...) given a 3-day TTL
    and `trace_log` off, so ClickHouse's own logging does not wear the slow disk. This is
    housekeeping, not a resource cap.
- `avn_analytics/ch/`: client wrapper (connection pool, settings per read, `query_id`, kill on
  cancel), versioned DDL migrations (`ch/schema/NNN_*.sql`, applied at startup, recorded in a
  `schema_migrations` table), helpers for `FINAL` reads and versioned writes.
- Settings: `AVN_CLICKHOUSE_URL`, `AVN_CLICKHOUSE_USER`, `AVN_CLICKHOUSE_PASSWORD`,
  `AVN_CLICKHOUSE_READ_USER`, `AVN_CLICKHOUSE_READ_PASSWORD`, `AVN_CLICKHOUSE_DATABASE`, query
  limits (`AVN_QUERY_SECONDS`, `AVN_QUERY_MEMORY`), documented in `.env.example` and the README
  Configuration table.
- **Test harness without Docker.** `scripts/setup.sh` downloads the pinned ClickHouse single
  binary into `~/.cache/avn-analytics/` (checksum verified), the same way it builds SQLite today.
  A pytest session fixture starts one throwaway server on a free port in a temp dir; each test
  gets its own database. `scripts/dev.sh` starts one too. Dev machines never need Docker for this.
- Gate: the app starts against an empty ClickHouse, migrations apply twice without error, the test
  fixture runs on the dev box.

### Phase 1 — Data model and records inventory (≈ 3–4 days)

- DDL for `events` (§2.1) and every app-record table (§2.5), one migration each.
- The transaction inventory in §2.5, written into this folder as `RECORDS.md`.
- Read-time interpretation tables: dictionary, mappings, environment fixes, player groups, saved
  groups, highlight rules.
- Gate: every SQLite table in `storage.py` and the registry has a ClickHouse home or is listed as
  deleted (§2.6).

### Phase 2 — Ingest writes ClickHouse (≈ 3 days)

- `POST /v1/events`: validate exactly as today, drop known IDs (§2.2), insert with
  `async_insert=1, wait_for_async_insert=1` (ClickHouse batches many small requests itself; the
  SDK gets its 200 only after the data is on disk). If ClickHouse is unreachable the request
  answers 503 so the SDK keeps the batch and retries (confirm the SDK's retry/queue behaviour in
  Unity before cutover).
- **During the migration only**, ingest writes both SQLite (unchanged) and ClickHouse; a
  ClickHouse error is logged and does not fail the request. This exists only so phases 4–6 can be
  checked against live data; it is removed at cutover. It is not a rollback path.
- `POST /v1/config` build manifests and `ingest_tally` move with it.
- Gate: on the server, new events appear in ClickHouse within seconds with matching counts per
  game per hour for 24 h.

### Phase 3 — Backfill existing events (≈ 2 days, mostly waiting)

- `python -m avn_analytics.ch.backfill --game ID|--all`: reads each game's SQLite `events` in
  `rowid` chunks (read-only, one short read transaction per chunk so the WAL can reset), turns
  rows into envelopes with `storage.full_event`, inserts in large blocks. Resumable from the last
  rowid; safe to re-run (`ReplacingMergeTree` + the ID check).
- No archive import: archiving was never switched on in production (`AVN_ARCHIVE_DIR` unset), so
  every raw event is still in SQLite.
- Verify per game and per UTC day: event count, distinct players, distinct `event_id`, min/max
  time, and a sum over one numeric parameter. Output a table; any mismatch blocks phase 7.
- Record the ClickHouse size on disk per game next to the SQLite size (expected several times
  smaller; measured, not assumed).
- Gate: all games match; the box stays usable while it runs (run it at a quiet hour, one game at a
  time, biggest last).

### Phase 4 — Shared read layer (≈ 5–7 days)

- `ch/filters.py`: one builder for the dashboard filters (`filterQuery`/`filterBody` contract),
  event rules (`RULE_OPS`, `CONDITION_OPS`), segments, player groups, environment fixes, test
  data, versions/builds, viewer offset. `tests/test_rule_parity.py` and `tests/test_conditions.py`
  are re-pointed at it so server and browser still agree.
- `ch/sessions.py`: sessions and their outcome in SQL (window over each player's events by
  `(client_time, event_id)`), replacing `session_state` replay and `activity_sessions`.
- `ch/players.py`: per-player lifetime facts (first seen, first `first_open` / `Install`,
  revenue, purchases, levels, ad shows, attribution values) as one grouped query, replacing
  `player_summary` / `player_days` / `player_values`.
- `ch/levels.py`: level attempts in SQL (split at level starts, hours, envelope changes, joined by
  `ATTEMPT_ID`), replacing `level_rows`.
- Each module gets tests that compare its answers with the current SQLite implementation on the
  deterministic synthetic games (`tests/synthetic.py`), using the existing parity questions.

### Phase 5 — Pages, worst first — DONE

Every page keeps its route and JSON shape; only the function behind it changes. For each one:
port, parity test on synthetic games, then a **read-only comparison script on the server** that
asks old and new the same question for the big games and prints both answers and both times.

| Wave | Pages / routes |
|---|---|
| A (timeouts first) | Games list (`/v1/overview`), game Overview (`insights/summary`), Sessions, Performance, Churn risk, Live/health |
| B (minutes today) | Levels (+ difficulty, features, players), Players (+ chips, group counts, player summary), Content/catalog, Events (+ detail), filter menus (`facets`), mapping status |
| C | Retention, Acquisition (+ cohorts, LTV, costs), Ads (revenue, delivery, failures, placements, creatives, states), Who stays, Funnels, Journeys, Story, Highlights, Device specs, Version data |
| D | Player page (raw events, profile, levels, story), Dictionary / Event setup / Discovery / dictionary import, Status (database health from `system.parts` / `system.disks` / `system.merges`), Usage |

Target for every page: **under 2 s on first load** for the biggest game over 30 days, on the
production box. A page that misses it gets a measured fix (a typed parameter column, a
projection, or as a last resort a duplicate-safe view), never a new summary subsystem.

### Phase 6 — NutBot, MCP and exports — DONE (experiments outside this base)

- All NutBot tools (about 55) and the 48 MCP read-only tools re-pointed at the read layer (most only
  change through the functions they already call; `counting.py`, `compare.py`, `bounded.py`,
  `nutbot_groups.py`, `player_tools.py` need real rewrites). `scripts/nutbot_questions.py` must
  still pass.
- Exports: `SELECT ... FORMAT Parquet` / `JSONEachRow` straight from ClickHouse into the ZIP;
  `events.md` / `ANALYSIS.md` unchanged.
- Remote Config, audiences (behaviour rules now one query), A/B test results
  (`experiment_stats` from player-day aggregates computed on the fly), the planner, campaign
  costs, usage log, db health: storage moved per `RECORDS.md`.

### Phase 7 — Cutover and removal — DONE (code; owner operates production)

The v0.2.0 release removes every obsolete path in §2.6 at once. All pages/tools/exports use
ClickHouse, with frozen expected answers and no executable SQLite oracle. The owner stops the
apps, runs the 0.1.x record-copy and verification commands, deploys 0.2.0 and removes the old
files by hand; see DEPLOYMENT.md "Upgrading from 0.1.x". There is no intermediate dual-write
cutover release or store switch. ClickHouse is always started by Compose and the dev script.

Problems found after cutover are fixed forward; there is no switch back.

Versioning: every release before cutover stays 0.1.x (additive, off by default). The cutover-and-
removal release is **v0.2.0**: ClickHouse becomes required and
a 0.1.x release can no longer run on the same data.

### Phase 8 — Measure, then cap (≈ 2 weeks of normal running, then ½ day)

- Record ClickHouse memory and CPU (`system.asynchronous_metric_log`, `docker stats`) through
  normal days, busy hours and an export/NutBot-heavy session.
- Then set: compose `mem_limit` / `cpus`, ClickHouse `max_server_memory_usage`, per-query
  `max_memory_usage`, and the `avn_read` profile limits, from the measured peaks plus headroom.
- Until then, watch for: the host swapping, the other tenant's processes being slowed, and
  ClickHouse's own default (it assumes it may use ~90 % of RAM). If the box is squeezed before the
  two weeks are up, set a provisional cap early.

**Total: roughly 6–8 weeks of agent work**, most of it phases 4–6. The engine move is small; the
real work is rewriting each page's logic as SQL and proving the answers match.

---

## 4. How the work runs

- Integration branch `ch/main`; one branch per item. At most 2 agents in parallel (dev box RAM;
  each test run also starts a ClickHouse test server).
- Every branch: `scripts/check.sh` green, parity tests for what it ported, and for pages the
  server comparison output pasted into the branch notes.
- UI is not expected to change. If a page's JSON must change, the `ui-review` skill applies.
- Agents never deploy, push, run docker on the production box or touch real data directories;
  read-only comparison scripts on the server are run by the owner or with the owner's say-so.

## 5. Testing strategy

| Layer | How |
|---|---|
| Schema & client | migrations idempotent; insert/read round trip of every envelope field |
| De-duplication | retries inside a batch, across batches, two racing identical batches → exact counts with `FINAL` |
| Filters / rules | `test_rule_parity`, `test_conditions` against the new builder |
| Each page and tool | same question to old (SQLite) and new (ClickHouse) on the synthetic games → identical JSON (or a documented, owner-approved difference) |
| Real data | read-only server scripts per wave: answers + times for the big games |
| Load | ingest benchmark (`scripts/benchmark.py ingest`) re-pointed: sustained events/s and p95 ingest latency no worse than today |

The old-vs-new comparison tests exist only until phase 7; after that each page's expected answers
on the synthetic games are frozen as plain fixtures.

## 6. Risks

| Risk | Mitigation |
|---|---|
| Duplicate events counted | §2.2: ID check at ingest + `ReplacingMergeTree` + `FINAL` for exact reads; no sum/count views over raw inserts |
| Answers drift from today's | parity tests per page + real-data comparison before cutover; intended differences listed in the branch notes for the owner |
| App records lose "all or nothing" changes | single writer per table, ordered idempotent writes, `RECORDS.md` reviewed by the owner in phase 1 |
| ClickHouse uses too much memory on a shared box (no caps yet) | phase 8 monitoring; provisional cap if the box is squeezed earlier |
| Many tiny inserts | async inserts with wait; one insert per HTTP batch |
| Disk wear from ClickHouse's own logs | system log TTLs, `trace_log` off |
| Odd client timestamps | parsed best-effort, original kept in `client_ts_raw`, counted on Data health |
| No rollback after cutover | owner's choice; mitigated by dual-write verification before cutover and fixing forward |
| ClickHouse upgrades | exact version pinned; upgrades are a deliberate change with the test suite run on the new binary |

## 7. Open decisions for the owner

1. ~~Raw event retention~~ **Decided (owner, 2026-12-07): keep every raw event.** No 45-day
   limit, no archive, no ClickHouse `TTL` on `events`.
2. ~~When to start~~ **Decided: now.** The Games-list anonymous-count fix shipped first (v0.1.67).
