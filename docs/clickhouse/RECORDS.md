# App records in ClickHouse: inventory and write rules

Status: **ClickHouse only in v0.2.0**. This inventory preserves the migration rationale.
Rows marked *fx* describe future Remote Config/experiments work, outside the cutover base.
DDL lives in `avn_analytics/ch/schema/`; all active app-record services use it unconditionally.

Scope: every SQLite table the app creates on `ch/main` (registry `registry.sqlite3` and the
per-game `games/<id>.sqlite3` files), plus the tables of the unmerged `feat/experiments` branch
(Remote Config, audiences, A/B tests, the planner, NutBot agent instances, experimental
features), which will exist by the time the move lands. Temporary tables (`CREATE TEMP TABLE`,
used inside one read) are not listed: they go away with the reads that use them.

Line numbers point at `ch/main` for modules that exist there, and at `feat/experiments` for
`remote_config.py`, `audiences.py`, `experiments.py`, `experiment_ai.py`, `features.py` and
`nutbot_agents.py` (marked *fx*).

**Result:** 98 SQLite tables. **57 move** to ClickHouse (as 58 tables: `dictionary_drafts` is
folded into `dictionary`, and two small tables are new: `mcp_key_use`, `experiment_alerts_seen`).
**41 are deleted** (PLAN.md §2.6). The gate of phase 1 ("every SQLite table has a ClickHouse
home or is listed as deleted") holds; 5 questions for the owner are at the end.

---

## 1. Conventions

These hold for every record table (all files except `010_events.sql`).

| Rule | Why |
|---|---|
| Edited tables are `ReplacingMergeTree(row_version[, is_deleted])`, keyed by the row's ID; every write inserts the whole row again with a higher `row_version` | ClickHouse has no `UPDATE` for small rows; the newest version wins |
| `row_version` = the writer's monotonic clock in microseconds (`max(now_us, last + 1)`) | one writer per table, so versions never tie or go backwards |
| `is_deleted = 1` is a hard delete (a tombstone row), only on tables that delete rows. `deleted_at` stays a plain column where the website can undo a delete (restore) | |
| Readers use `FINAL` | tables are tiny; `FINAL` gives the newest version and hides tombstones before merges run |
| Append-only logs are plain `MergeTree` with a monotonic microsecond `id` (below 2^53, the website reads it as a number) | `audit_log`, `rc_audit`, `nutbot_messages`, `usage_log`, `experiment_alerts`, `rc_versions` |
| Counters are `SummingMergeTree` / `AggregatingMergeTree`; readers always `sum()` / `max()` with `GROUP BY` | merges are background work and may not have run |
| No `PARTITION BY` on record tables | one `INSERT` is one part, so it lands all or nothing (one statement = one block; record writes are far below `max_insert_block_size`) |
| Record writes are synchronous inserts (`async_insert=0`) | the next read sees them (read your own write) |
| **One writer process per table.** Check-then-write rules (unique names, capacity limits, "already decided") are checked by that process while it holds an in-process lock for the key (game, workspace, person …) | there are no transactions; a second process could pass the same check at the same moment. The admin and ingest apps run one process each (`uvicorn --workers 1`, compose.yaml / Dockerfile): that must stay so |
| A change that touches several rows or tables is a sequence of idempotent inserts. **The row that makes the change visible goes last.** A crash in between leaves an invisible or harmless state, never a half-made visible one | replaces `BEGIN … COMMIT` |

Writer processes: **ingest** (`create_ingest_app`: `POST /v1/events`, `POST /v1/config`),
**admin** (`create_admin_app`: website, NutBot, MCP, the planner loop, usage folding, campaign
cost fetches), **worker** (`python -m avn_analytics.materialize`). Today SQLite's file locks let
any process write any table; the "today" column shows who does.

Size classes: **tiny** < 100 rows, **small** < 10 k, **medium** < 1 M, **large** ≥ 1 M.

---

## 2. Tables that move

### 2.1 Registry (`registry.sqlite3`)

| SQLite table | Owner module | Contents | Size | Writes today | ClickHouse table (file) · engine · ORDER BY | CH writer |
|---|---|---|---|---|---|---|
| `games` | storage.py | game name, bundle ID, platform, notes, archived, workspace, icon time, threshold overrides | tiny | admin | `games` (020) · Replacing(v, del) · `id` | admin |
| `api_keys` | storage.py | ingest keys (hash, prefix, label, revoked, full key for new keys) **and** the per-minute request counter (`window`, `requests`) | tiny | admin; ingest bumps the counter per request | `api_keys` (020) · Replacing(v, del) · `(game_id, id)`; counter not kept: open question 2 | admin |
| `workspaces` | auth.py | name, default thresholds | tiny | admin | `workspaces` (020) · Replacing(v, del) · `id` | admin |
| `workspace_nutbot` | auth.py | who may use NutBot per workspace | tiny | admin | `workspace_nutbot` (020) · Replacing(v, del) · `workspace_id` | admin |
| `workspace_members` | auth.py | person × workspace role | tiny | admin | `workspace_members` (020) · Replacing(v, del) · `(workspace_id, email)` | admin |
| `team_users` | auth.py | people, global admin flag, last seen (hourly) | tiny | admin | `team_users` (020) · Replacing(v, del) · `email` | admin |
| `game_access` | auth.py | member × game grants | small | admin | `game_access` (020) · Replacing(v, del) · `(email, game_id)` | admin |
| `audit_log` | auth.py | who changed what | small | admin | `audit_log` (020) · MergeTree · `(at, id)` | admin |
| `workspace_standard` | avn_events_standard.py | uploaded events standard per workspace | tiny | admin | `workspace_standard` (020) · Replacing(v, del) · `workspace_id` | admin |
| `mcp_keys` | mcp_keys.py | MCP keys, scopes, enabled; `calls` / `last_used_at` counters | tiny | admin | `mcp_keys` (050) · Replacing(v, del) · `id`; counters → `mcp_key_use` (050) · Aggregating · `(key_id, day)` | admin |
| `nutbot_chats` | nutbot_chats.py | chat per person × game, title, agent session, soft delete | small | admin | `nutbot_chats` (050) · Replacing(v, del) · `(email, game_id, id)` | admin |
| `nutbot_messages` | nutbot_chats.py | messages, tool traces, token use | medium | admin | `nutbot_messages` (050) · MergeTree · `(chat_id, id)` | admin |
| `nutbot_reports` | nutbot_reports.py | saved findings | small | admin | `nutbot_reports` (050) · Replacing(v, del) · `(game_id, id)` | admin |
| `usage_log` | usage.py | one row per recorded read, kept `AVN_USAGE_DAYS` | medium | admin | `usage_log` (060) · MergeTree, monthly partitions · `(at, id)` | admin |
| `usage_daily` | usage.py | folded daily totals (+ `pending_ms` histogram while a day folds) | small | admin | `usage_daily` (060) · Replacing(v) · `(day, game_id, surface, what, source, outcome)`; `pending_ms` dropped (a day folds whole) | admin |
| `db_health` | db_health.py | first sample per game per UTC day | small | worker | `db_health` (060) · Replacing(v, del) · `(game_id, date)`; columns become ClickHouse part sizes | worker |
| `analytics_worker_control` | materialize.py | desired worker state, revision | tiny (1 row) | admin (every process inserts the default row at start) | `analytics_worker_control` (060) · Replacing(v) · `id` | admin |
| `analytics_worker_status` | materialize.py | worker heartbeat, job, errors | tiny (1 row) | worker | `analytics_worker_status` (060) · Replacing(v) · `id` | worker |
| `campaign_costs` | costs.py | cost/installs per app × day × network × campaign | small–medium | admin | `campaign_costs` (060) · Replacing(v, del) · `(app_id, day, network, campaign)` | admin |
| `campaign_cost_versions` | costs.py | installs per app version | small–medium | admin | `campaign_cost_versions` (060) · Replacing(v, del) · `(…, app_version)` | admin |
| `campaign_cost_fetches` | costs.py | last fetch per app (range, state) | tiny | admin | `campaign_cost_fetches` (060) · Replacing(v) · `app_id` | admin |
| `game_cost_settings` | costs.py | cost app ID, goals per game | tiny | admin | `game_cost_settings` (060) · Replacing(v, del) · `game_id` | admin |
| `game_features` *fx* | features.py | experimental features per game | tiny | admin | `game_features` (070) · Replacing(v, del) · `(game_id, feature)` | admin |
| `nutbot_agents` *fx* | nutbot_agents.py | extra agent instances (no keys) | tiny | admin | `nutbot_agents` (050) · Replacing(v, del) · `id` | admin |
| `nutbot_agent_defaults` *fx* | nutbot_agents.py | default agent for chats / planner | tiny | admin | `nutbot_agent_defaults` (050) · Replacing(v, del) · `key` | admin |
| `experiment_learnings` *fx* | experiment_ai.py | learnings across games | small | admin | `experiment_learnings` (080) · Replacing(v) · `id` | admin |
| `game_profiles` *fx* | experiment_ai.py | game profile for learning similarity | tiny | admin | `game_profiles` (080) · Replacing(v, del) · `game_id` | admin |
| `experiment_agent_tasks` *fx* | experiment_ai.py | planner wake-ups (queued → running → done) | small | admin (claims); worker and admin insert | `experiment_agent_tasks` (080) · Replacing(v) · `(game_id, id)` | admin (open question 1) |

### 2.2 Per game (`games/<id>.sqlite3`)

In ClickHouse these are single tables with `game_id` first in the key.

| SQLite table | Owner module | Contents | Size | Writes today | ClickHouse table (file) · engine · ORDER BY | CH writer |
|---|---|---|---|---|---|---|
| `events` | storage.py | raw events | large (~22 M, all games) | ingest; admin deletes app versions (cleanup.py) | `events` (010) · Replacing · `(game_id, event_date, player, client_time, event_id)`, partition `(game_id, clamped client month)` | ingest inserts; admin only deletes |
| `dictionary` | storage.py | event definitions (description, params, labels, hidden, canonical) | small | admin; **ingest once per game** (standard level mappings) | `dictionary` (030) · Replacing(v, del) · `(game_id, name)` | admin (open question 3) |
| `dictionary_drafts` | storage.py | unconfirmed agent-written text per (event, field) | small | admin | folded into `dictionary.drafts` (JSON) | admin |
| `dictionary_imports` | storage.py / dictionary_import.py | each import with its changes, undone_at | small | admin | `dictionary_imports` (030) · Replacing(v) · `(game_id, id)` | admin |
| `environment_fixes` | storage.py / insights.py | "count environment X of this build as Y" | tiny | admin | `environment_fixes` (030) · Replacing(v, del) · `(game_id, id)` | admin |
| `player_group_library` | storage.py / group_library.py | saved player groups, chip groups, checks (soft delete) | small | admin | `player_group_library` (030) · Replacing(v) · `(game_id, id)` | admin |
| `highlight_rules` | storage.py / highlights.py | saved highlight rules | tiny | admin | `highlight_rules` (030) · Replacing(v, del) · `(game_id, id)` | admin |
| `funnels` | storage.py | saved funnels | tiny | admin (website, NutBot) | `funnels` (030) · Replacing(v, del) · `(game_id, id)` | admin |
| `standard_setup` | storage.py | one-time setup steps done | tiny | ingest (level mappings) | `standard_setup` (030) · Replacing(v) · `(game_id, step)` | admin (open question 3) |
| `ingest_tally` | storage.py | per day × platform × version × delivery: stored, duplicates, refused | small | ingest; admin deletes app versions | `ingest_tally` (040) · Summing · `(game_id, day, platform, app_version, delivery)` | ingest |
| `sessions` | storage.py | environment each session declared | medium | ingest | `session_environments` (040) · Replacing(v) · `(game_id, session_id)` | ingest |
| `rc_variables` *fx* | remote_config.py | draft config variables | small | admin (also via a test's ship) | `rc_variables` (070) · Replacing(v) · `(game_id, key)` | admin |
| `rc_overrides` *fx* | remote_config.py | draft overrides, ordered | small | admin | `rc_overrides` (070) · Replacing(v, del) · `(game_id, id)` | admin |
| `rc_builds` *fx* | remote_config.py | build manifests, first seen | small | ingest (`POST /v1/config`) | `rc_builds` (070) · Aggregating (`any`, `min`) · `(game_id, manifest_hash)` | ingest |
| `rc_versions` *fx* | remote_config.py | published snapshots | small | admin **and worker** (safety stop, time limit, bandit weights publish a refresh) | `rc_versions` (070) · MergeTree · `(game_id, version)` | admin (open question 1) |
| `rc_settings` *fx* | remote_config.py | holdout, kill switch, AI mode, the test queue's order … | tiny | admin (and first read inserts defaults) | `rc_settings` (070) · Replacing(v) · `(game_id, key)` | admin |
| `rc_audit` *fx* | remote_config.py | Remote Config audit log | small | admin and worker | `rc_audit` (070) · MergeTree · `(game_id, at, id)` | admin (open question 1) |
| `rc_requests` *fx* | remote_config.py | variable requests | tiny | admin; worker marks accepted → live | `rc_requests` (070) · Replacing(v) · `(game_id, id)` | admin (open question 1) |
| `releases` | releases.py | release notes the editor plugin sends after a build | tiny | ingest (`POST /v1/releases`) | `releases` (130) · Replacing(v) · `(game_id, app_version, build)` | ingest |
| `history_notes` | releases.py | notes people add to a game's history | tiny | admin | `history_notes` (130) · Replacing(v, del) · `(game_id, id)` | admin |
| `audiences` *fx* | audiences.py | audience rules (soft delete) | tiny | admin | `audiences` (070) · Replacing(v) · `(game_id, id)` | admin |
| `audience_members` *fx* | audiences.py | behaviour-rule members, protected players | medium | worker | `audience_members` (070) · MergeTree + generation · `(game_id, player, audience_id, generation)` | experiments pass |
| `audience_state` *fx* | audiences.py | last computation per audience | tiny | worker; admin deletes on edit | `audience_state` (070) · Replacing(v, del) · `(game_id, audience_id)`; staleness via `rules_version`, so the admin no longer writes it | experiments pass |
| `experiments` *fx* | experiments.py | A/B tests | tiny | admin and worker | `experiments` (080) · Replacing(v, del) · `(game_id, id)` | admin (open question 1) |
| `experiment_layers` *fx* | experiments.py | salt per layer, made once | tiny | admin | `experiment_layers` (080) · Replacing(v) · `(game_id, layer)` | admin |
| `experiment_enrolments` *fx* | experiments.py | player × test variant, applied/exposed time | medium | worker | `experiment_enrolments` (080) · Aggregating · `(game_id, player, experiment_id)` | experiments pass |
| `experiment_cursor` *fx* | experiments.py | how far enrolment read (facts id) | tiny | admin (start) and worker | `experiment_cursor` (080) · Replacing(v) · `(game_id, name)`, by server time | experiments pass (start inserts only when none: open question 1) |
| `experiment_results` *fx* | experiments.py | latest computed result per test | tiny | worker; admin on "refresh now" | `experiment_results` (080) · Replacing(v = computed_at) · `(game_id, experiment_id)` | both write a whole result; newest wins |
| `experiment_alerts` *fx* | experiments.py | alerts (+ `seen` flag) | small | worker inserts; admin marks seen | `experiment_alerts` (080) · MergeTree · `(game_id, at, id)` + `experiment_alerts_seen` (080) · Replacing(v) · `game_id` | pass inserts alerts; admin writes the seen mark |
| `experiment_goals` *fx* | experiment_ai.py | goals; weekly review stamp | tiny | admin; worker stamps `reviewed_at` | `experiment_goals` (080) · Replacing(v) · `(game_id, id)` | admin (open question 1) |
| `experiment_proposals` *fx* | experiment_ai.py | the planner's proposals and decisions | small | admin | `experiment_proposals` (080) · Replacing(v) · `(game_id, id)` | admin |

Counted: 28 registry + 29 per game = 57 SQLite tables move.

### 2.3 New in ClickHouse

| Table | Why |
|---|---|
| `mcp_key_use` (050) | SQLite bumped `mcp_keys.calls` on every MCP call. Rewriting the whole key row per call would race with an admin editing the key; per-day use rows (summed on read) never touch the key |
| `experiment_alerts_seen` (080) | SQLite flipped `seen` on alert rows the worker wrote. One "seen through id" mark per game keeps the alert log append-only with one writer each |
| `config_delivery_stats` (150) | Per-request outcomes and per-variable source counts from `/v1/config`; ingest buffers bounded batches, hashes player IDs, and readers sum requests plus `uniqExact` players across append-only MergeTree rows. Rows expire after 90 days |

---

## 3. Tables that are deleted (PLAN.md §2.6)

| SQLite table(s) | Where | Module | Why it goes |
|---|---|---|---|
| `db_health_checkpoint` | registry | db_health.py | WAL checkpoints are a SQLite concept |
| `retention_settings`, `retention_status`, `retention_problems` | registry | retention.py | retention and archive removed (every raw event kept, owner decision); `retention_problems` also carried facts-layout and summary-rebuild problems, which go with the facts |
| `flows` | per game | storage.py | created but never read or written by any code |
| `analytics_facts`, `analytics_facts_next`, `analytics_meta`, `analytics_changes` | per game | analytics.py | facts layer replaced by the `events` table |
| `activity_hours`, `activity_sessions` | per game | activity.py | summary; pages query events directly |
| `event_name_stats`, `event_param_stats`, `event_name_players` | per game | event_stats.py | summary |
| `player_day_events` | per game | event_days.py | summary |
| `player_summary`, `player_days`, `player_values` | per game | player_lifetime.py | summary (readers become queries, phase 4 `ch/players.py`) |
| `level_attempts`, `level_player_parts`, `level_attempt_starts`, `level_archived_keys` | per game | level_rows.py | summary (phase 4 `ch/levels.py`) |
| `activity_meta`, `event_stats_meta`, `event_days_meta`, `players_meta`, `level_attempts_meta` | per game | summaries.py | per-summary version/cursor tables |
| `retention_events`, `retention_parts`, `retention_part_players`, `retention_session_facts`, `retention_packed_sessions` | per game | retention.py | retention and archive removed |
| `archive_rebuild_facts`, `archive_rebuild_parts` | per game | archive_rebuild.py | archive removed |
| `analytics_views`, `analytics_queue`, `analytics_parts`, `analytics_group_tokens`, `analytics_level_staging`, `analytics_level_players`, `analytics_level_groups` | per game | materialize.py (`_RETIRED_TABLES`) | retired prepared views, already being drained |

Counted: 4 registry + 37 per game = 41 deleted.

Not a table but also not carried over: SQLite's `UNIQUE` / `CHECK` / foreign-key constraints and
`ON DELETE CASCADE`. Each one is listed below with the writer check or the delete order that
replaces it.

---

## 4. Multi-statement writes and how each maps

Every `with storage.connect(...)` block is one transaction (`connect` wraps the connection in
`with connection:`), so a block that writes twice is listed even without an explicit `BEGIN`.
"Check-then-write" means a read decides whether the write is allowed.

Notation: **→** the ClickHouse write order (each step an idempotent insert unless it says
DELETE); **last** names the write that makes the change visible; **crash** says what a crash
between the steps leaves.

### 4.1 Games, keys and ingest (storage.py)

| Where | What it guarantees today | ClickHouse |
|---|---|---|
| `storage.py:294` `register_game` (BEGIN IMMEDIATE) | `(bundle_id, platform)` unique (check + UNIQUE); game file, game row and first key created together | admin lock on `(bundle_id, platform)`, check `games FINAL` → `api_keys` row → **last** `games` row. Crash: an orphan key for a game ID nobody can see; harmless (the key is refused because `authorize_ingest` joins the game). No per-game file any more |
| `storage.py:488` `update_game` (BEGIN IMMEDIATE) | game exists; new bundle ID not taken by another game on that platform; several columns change together | admin lock on the game and on the new `(bundle_id, platform)`; one `games` row with all changes (one insert, atomic) |
| `storage.py:521` `delete_games` (BEGIN IMMEDIATE) | keys and game rows removed together; files moved to `data/deleted/` and put back if anything fails | → key and grant tombstones → copy the game's events to `deleted_game_events` and remove copied keys from `events` → **last** `games` tombstone. Crash before the tombstone: the game shows with no keys; deleting again finishes it |
| `storage.py:592` `authorize_ingest` (BEGIN IMMEDIATE) | key valid, game not archived, per-minute counter read and bumped atomically | read `api_keys` + `games` `FINAL` (the ingest process reuses a valid lookup for 30 s, `game_records.AUTH_CACHE_SECONDS`; a revocation, archive, deletion or approval change made in the admin app moves the shared `approval_generation` value in `connect_state`, which the ingest process reads at most once a second (`GameRecords._shared_generation`), so it takes effect within about a second there, and at once in the same process); the counter is open question 2 |
| `storage.py:625` `ingest` (one block, plus `map_standard_levels` inside it) | events, the tally rows and session environments stored together; duplicates skipped by the primary key | ingest: drop known IDs (PLAN §2.2) → `events` insert (waits for the flush) → `ingest_tally` → `session_environments`; then answer 200. **last** = the 200 to the SDK. Crash after events: events stored but untallied, session environments missing until the session's next batch; the SDK retries, the retry is tallied as duplicates. The tally is a "what arrived" counter, so this is accepted (also noted in 040). Session environments are written after events on purpose: the reverse could tag a session with an environment whose events never arrived, which is harmless too, but events-first keeps every write behind the data |
| `storage.py:724` `map_standard_levels` (inside `ingest`) | once per game, check-then-write: mapping only when nothing is mapped yet, then the step is marked done | open question 3 (move out of ingest). In the admin app: game lock → check `standard_setup` and `dictionary` → `dictionary` row → **last** `standard_setup`. Crash: the step runs again; it re-checks "anything mapped?" and finds its own mapping, so it only marks the step |
| `storage.py:751` `write_definition` / `:780` `delete_definition` / `:800` `confirm_definition` | definition and its drafts change together | one `dictionary` row (definition + `drafts`) per change; delete is one tombstone. No multi-table write left |
| `storage.py:184` `upgrade_game_database` (fills `sessions` once from old events) | — | goes away: the backfill (phase 3) writes `session_environments` from the old `sessions` tables |
| `storage.py:712` `record_rejected` (single write) | — | ingest inserts one `ingest_tally` row with `rejected = 1` |

### 4.2 Accounts (auth.py, avn_events_standard.py)

| Where | What it guarantees today | ClickHouse |
|---|---|---|
| `auth.py:186` `initialize` (start-up) | first start with workspaces: a Default workspace, members copied from roles, games without a workspace assigned, the configured admin made admin | runs once in the admin app at start, idempotent: → `workspaces` Default (only if none) → `workspace_members` → `team_users` role changes → `games` without a workspace → admin's `team_users` row. Crash: the next start repeats the missing steps (each checks first). `bootstrap_pending` keeps the membership copy due across a stopped startup, even if all legacy people were members. |
| `auth.py:306` `_team_member` | check then hourly `last_seen_at` stamp | admin re-inserts the person's row with the new stamp under the person's lock |
| `auth.py:425` `create_workspace` / `:468` `rename_workspace` | name unique (check + unique index on `lower(name)`) | admin lock on the lower-cased name → `workspaces` row; audit row after (separate today too) |
| `auth.py:396` `set_nutbot_access` / `:452` `set_analytics_thresholds` | workspace exists | one row each |
| `auth.py:495` `move_game` (BEGIN IMMEDIATE) | same-name siblings (other platforms) move together; no name/platform clash in the destination; their grants dropped | admin lock (destination workspace) → check clashes → `game_access` tombstones for the games → **last** `games` rows (all siblings in one insert). Crash after the grants: games still in the old workspace without member grants; leads and admins unaffected; moving again finishes it |
| `auth.py:530` `delete_workspace` (BEGIN IMMEDIATE) | confirm text; never the last workspace; games moved (clash-checked) or deleted; grants, members, NutBot setting and the workspace removed together | admin lock → games: moved (one `games` insert) or deleted (4.1 `delete_games`, before the workspace goes, unlike today where files go after) → `workspace_members` tombstones → `workspace_nutbot` tombstone → **last** `workspaces` tombstone. Grants are dropped before moving games (or by 4.1 on game deletion), so a retry after the move cannot leave an old grant attached to a game. Crash: the workspace still exists, emptied; deleting again finishes it |
| `auth.py:641` `_grant` (inside add/update person) | a member's grants in one workspace replaced | tombstones for grants not wanted + rows for new ones in **one** `game_access` insert (atomic) |
| `auth.py:658` `add_person` | email not already in the workspace; person created or named; membership; grants | admin lock on the email → `team_users` → `game_access` → **last** `workspace_members`. Crash before the membership: a person with no workspace (refused at sign-in, as today for such people) and grants that do nothing; adding again finishes it |
| `auth.py:701` `update_person` | at least one admin; the primary admin keeps admin; role change clears per-game grants for leads | admin lock on the email (and a global "admins" lock for the last-admin check) → `team_users` → `game_access` tombstones → `workspace_members`. Each step stands alone; a crash leaves the earlier changes applied, which is what a person sees if they had saved the fields one at a time |
| `auth.py:760` `remove_person` | at least one admin; memberships, grants and the person removed together | → `game_access` tombstones → `workspace_members` tombstones → **last** `team_users` tombstone (whole removal). Crash: the person stays with fewer rights; removing again finishes it |
| `auth.py:815` `set_game_members` | grants of one game replaced | one `game_access` insert with tombstones and new rows |
| `auth.py:834` `forget_game` | — | tombstones for the game's grants (part of 4.1 `delete_games`) |
| `avn_events_standard.py:144` `upload` / `remove` | one row | one `workspace_standard` row / tombstone |

### 4.3 Per-game settings (group_library.py, highlights.py, insights.py, dictionary_import.py, cleanup.py)

| Where | What it guarantees today | ClickHouse |
|---|---|---|
| `group_library.py:45` `save` (BEGIN IMMEDIATE) | at most `MAX_SAVED_ITEMS`; item exists and keeps its kind; `(kind, name)` unique among live items | admin game lock → checks on `player_group_library FINAL` → one row |
| `group_library.py:83` `restore` (BEGIN IMMEDIATE) | capacity; the name is still free | same lock and checks → one row with `deleted_at = NULL` |
| `highlights.py:23` `save_rule` (BEGIN IMMEDIATE) | at most 100; unique name | admin game lock → checks → one row |
| `insights.py:2127` `add_environment_fix` | same (from, version, build) retargets instead of adding; at most `MAX_ENVIRONMENT_FIXES` | admin game lock → check → one row (existing id or a new microsecond id) |
| `dictionary_import.py:491` `run` (BEGIN IMMEDIATE) | the dictionary still matches the preview; definitions, drafts and the import record change together | admin game lock → re-plan and compare the preview → **first** the `dictionary_imports` row (so the undo record exists before the change) → **last** one `dictionary` insert with every changed event (definitions + drafts, atomic). Crash after the import row: history shows an import that changed nothing; undoing it reverts nothing ("edited since") and marks it undone; running the preview again applies it |
| `dictionary_import.py:576` `undo` (BEGIN IMMEDIATE) | not already undone; reverts only text not edited since; marks undone | admin game lock → one `dictionary` insert (reverted rows, tombstones for events the import created) → **last** `dictionary_imports.undone_at`. Crash: reverted but not marked; undoing again finds every field "edited since", reverts nothing, marks it |
| `cleanup.py:101` `delete` (one BEGIN per 20 000 rowids, then the tally) | an app version's events and their facts removed in short steps so collection keeps writing; refused for archived games; tally rows removed after | admin: `DELETE FROM events WHERE game_id = ? AND app_version IN (…)` (lightweight delete, validated on 26.9) → `DELETE FROM ingest_tally …`. No facts. Crash between: tally rows of a version with no events left; repeating the delete finishes it. The 20 000-row windows go away (a ClickHouse delete does not block inserts) |

### 4.4 NutBot, MCP, usage, costs, health, worker control

| Where | What it guarantees today | ClickHouse |
|---|---|---|
| `nutbot_chats.py:182` `add_user` / `:196` `add_assistant` | message stored and the chat's `updated_at` (and first title) moved together | → `nutbot_messages` row → **last** `nutbot_chats` row (read, then re-insert with new `updated_at` / title). Crash: the message is there, the chat sorts by its older time |
| `nutbot_chats.py:348` `prune` | old / deleted chats removed; messages follow by `ON DELETE CASCADE` | → `nutbot_chats` tombstones → `DELETE FROM nutbot_messages WHERE chat_id IN (…)`. Crash: orphan messages nobody can open; the next prune deletes messages whose chat is gone |
| `nutbot_reports.py:107/156/181` `create` / `update` / `restore` | check-then-write on one row | one row each under the report's lock |
| `mcp_keys.py:227` `used` (per call) | `calls + 1`, `last_used_at` | one `mcp_key_use` row per call (or a flushed batch); the key row is never rewritten by a call |
| `mcp_keys.py:163/186/221` create / update / delete | one row | one row / tombstone |
| `nutbot_agents.py:192` *fx* `create` (BEGIN IMMEDIATE) | at most 12; a free slug ID | admin lock → check `nutbot_agents FINAL` → one row |
| `nutbot_agents.py:287` *fx* `delete` | agent and the defaults naming it removed together | → `nutbot_agent_defaults` tombstones → **last** `nutbot_agents` tombstone → the API key file. Crash: defaults cleared, agent still listed; deleting again finishes it |
| `nutbot_agents.py:306` *fx* `set_defaults` | chat and planner defaults together | one `nutbot_agent_defaults` insert with both keys (atomic) |
| `usage.py:259` `flush` | buffered rows in one insert | one `usage_log` insert |
| `usage.py:283` `maintain` (BEGIN IMMEDIATE, batches of `ROLLUP_BATCH`) | expired log rows folded into daily totals and removed atomically; p95 exact once a day is complete | fold a **whole UTC day** at a time: → `usage_daily` rows computed from all that day's log rows (deterministic) → **last** `DELETE FROM usage_log` for that day. Crash: the day is folded again to the same rows (Replacing keeps one). Readers use `usage_daily` and only the log IDs above each group's `folded_through` marker. The marker makes retry and late-row merging duplicate-safe when daily totals and detail coexist. Late rows add count and total, with p95 = max as today |
| `costs.py:209` `ensure` (BEGIN IMMEDIATE) | fetched rows replace the range; versions summed by key; the fetch row marks them fresh | admin lock on the cost app ID → `campaign_costs` (new rows + tombstones for rows in the range the fetch no longer returns, one insert) → `campaign_cost_versions` (summed in Python, same pattern) → **last** `campaign_cost_fetches`. Crash: rows new, fetch row old → the next page read fetches again |
| `costs.py:184` `save_settings` | one row | one row |
| `db_health.py:211` `step` / `:183` `_refresh_lag` | first sample of the day wins (`ON CONFLICT DO NOTHING`) | worker inserts only when `FINAL` shows no row for (game, day). The summary lag refresh goes (no summaries) |
| `db_health.py:59` `record_checkpoint` | — | goes (no WAL) |
| `materialize.py:74` `install_control` (every process at start) | the control row exists | admin inserts the default row if none; the worker reads a missing row as the default |
| `materialize.py:93` `set_desired` | revision + 1 with the new state | admin lock → read → one row with revision + 1 |
| materialize.py worker status writes | one row | worker re-inserts its one status row |

### 4.5 Remote Config (remote_config.py *fx*)

Every Remote Config change also writes an `rc_audit` row in the same transaction today. In
ClickHouse the audit row goes **before** the row that makes the change visible, so a visible
change always has its audit row; a crash can leave an audit row for a change that did not
happen, which the audit's own `after` value makes recognisable.

| Where | What it guarantees today | ClickHouse |
|---|---|---|
| `remote_config.py:149` `settings` (first read inserts defaults) | defaults exist | readers fall back to `DEFAULT_SETTINGS` for missing keys; no write on read |
| `:198` `save_settings` | settings, audit and (when a served setting changed) a new published version together | admin game lock → `rc_audit` → `rc_settings` (one insert, all changed keys) → **last** `rc_versions` refresh. Crash before the version: settings saved but not yet served; the next publish or refresh serves them. Same gap as open question 5 |
| `:247` `save_variable`, `:306` `archive_variable`, `:397` `save_override`, `:455` `delete_override` | checks (limits, types, in use by overrides/tests) + one draft row + audit | admin game lock → checks → `rc_audit` → one draft row. Drafts are not served, so nothing else |
| `:464` `order_overrides` | positions rewritten together | `rc_audit` → **one** `rc_overrides` insert with every override's new position |
| `:532` `publish` | expected version still current; new version number = max + 1; audit | admin game lock → compare `max(version)` → compile from the drafts → `rc_audit` → **last** `rc_versions` row. Crash: an audit row for a publish that did not happen; the draft is unchanged and can be published again |
| `:558` `refresh` (inside test / setting / audience changes) | new version with the current config part | always the **last** write of its caller |
| `:567` `rollback` | old version exists; new version from it | as `publish` |
| `:719` `register_build` (ingest, per `POST /v1/config`) | first sight of a manifest stored once (`INSERT OR IGNORE`) | ingest inserts `rc_builds`; every column is `any` / `min`, so two racing first requests are harmless (no lock, no read needed for correctness) |
| `:780` `_mark_live` (on admin reads of requests, and in the worker pass) | accepted requests whose key a build reports become live | one `rc_requests` row per request that went live; writer per open question 1 |
| `:794` `request_variable` | one open request per key, not an existing variable | admin game lock → checks → `rc_audit` → `rc_requests` |
| `:827` `decide_request` | still `requested`; then (separate transaction today) the variable is saved | lock → `rc_audit` → `rc_requests` row → `save_variable` as above. Crash before the variable: the request is accepted without its variable (same as today's two transactions); accepting is refused now ("already decided"), so a person adds the variable by hand |
| `features.py:92` *fx* `set_enabled` | registry row, then the game's audit row (two databases, not atomic today either) | `game_features` → `rc_audit` |

### 4.6 Audiences, A/B tests and the planner (audiences.py, experiments.py, experiment_ai.py *fx*)

| Where | What it guarantees today | ClickHouse |
|---|---|---|
| `audiences.py:154` `save` (BEGIN IMMEDIATE) | at most 100; live names unique; leads only for audiences in use or protected; computed members reset; if in use, a new version | admin game lock → checks → `rc_audit` → `audiences` row (its new `row_version` makes the old `audience_state` stale via `rules_version`, so no delete) → **last** `rc_versions` refresh if in use. Crash before the refresh: same as open question 5 |
| `audiences.py:232` `delete` (BEGIN IMMEDIATE) | not in use; soft delete; members and state removed | lock → check in use → `rc_audit` → `audiences` row with `deleted_at` (visible change) → `audience_state` tombstone → `DELETE FROM audience_members`. Crash after the soft delete: leftover members of a deleted audience, never read (no snapshot names it); the next pass removes members of deleted audiences |
| `audiences.py:417` `refresh_step` (worker; BEGIN IMMEDIATE) | each due audience's members replaced and its state stamped together; protected players likewise | per audience: new generation `g` → `audience_members` rows with generation `g` → **last** `audience_state` naming `g` → `DELETE` older generations. Readers take only the named generation. Crash: an unnamed generation, removed by the next pass |
| `experiments.py:301` `save` | draft only | one `experiments` row (status draft); delete of a draft is a tombstone |
| `experiments.py:386` `start` (BEGIN IMMEDIATE) | draft (or paused); config published; builds know the keys; free bucket range, or a confirmed split that also moves the running tests' ranges; layer salt made once; enrolment cursor set once; test row, audit and a new version together | admin game lock → all checks → `experiment_layers` (insert only if none) → `experiment_cursor` (only if none) → `experiments` row (running, range, ramp) → `rc_audit` → **last** `rc_versions` refresh (compiled after the test row, which it reads back). Crash before the version: open question 5 |
| `experiments.py:482` `pause`, `:497` `end`, `:512` `stop` | status change + audit + new version | as `start`: `experiments` → `rc_audit` → **last** `rc_versions` |
| `experiments.py:519` `decide` + `:579` `_ship` (BEGIN IMMEDIATE) | a running test is ended first; shipped values written to the draft (or as a first override for an audience) and straight into a new published version; decision recorded; audit | admin game lock → (end: `experiments` ended → `rc_audit` → `rc_versions`) → draft rows (`rc_variables` defaults, or every `rc_overrides` row in one insert with the new one first) → `rc_audit` → `rc_versions` with the shipped values → **last** `experiments` row with `status = decided`. Crash before the last step: values shipped, test still "ended", so deciding again ships the same values once more (a repeat version with the same config: harmless) and then records the decision |
| `experiments.py:669` `enrol_step` (worker; BEGIN IMMEDIATE) | enrolments and the cursor move together | → `experiment_enrolments` (duplicate-safe) → **last** `experiment_cursor`. Crash: the window is read again; `min` / `any` make that a no-op. Reads stop a safety lag before now (see 080) |
| `experiments.py:1287` `step` (worker; per test BEGIN IMMEDIATE) | result stored; safety stop / time limit ends the test (+ audit + new version); alerts; bandit weights + new version | → `experiment_results` → `experiment_alerts` → the end or weights change as `end` / `pause` above (`experiments` → `rc_audit` → **last** `rc_versions`). Runs in the process chosen by open question 1 |
| `experiments.py:649` `mark_alerts_seen` | all alerts seen | one `experiment_alerts_seen` row with the newest alert ID |
| `experiment_ai.py:172` `save_goal`, `:239` `propose`, `:539` `add_learning`, `:578` `delete_learning`, `:470` `save_profile` | limits (e.g. `MAX_PENDING_AI`) + one row | admin lock → checks → one row |
| `experiment_ai.py:335` `decide_proposal` | still pending; the approved action runs (its own transactions), then the proposal is marked | → the action (as above) → `rc_audit` → **last** `experiment_proposals` row. Crash before the mark: the proposal stays pending although carried out; approving again fails the action's own check ("already ran") and marks the proposal failed with that message. Same as today |
| `experiment_ai.py:844` `trigger` | no duplicate queued task for the same trigger | admin lock on the game → check → `experiment_agent_tasks` row (open question 1: today the worker also inserts) |
| `experiment_ai.py:874` `weekly_review` (worker) | goals stamped, then tasks queued | `experiment_goals` rows with `reviewed_at` → tasks. Writer per open question 1 |
| `experiment_ai.py:922` `next_task`, `:960` `finish_task` (admin planner loop) | skip tasks of games with AI off; per-game daily cap; claim the oldest | admin (one planner loop) → task rows: `skipped`, then the claimed one `running` |

### 4.8 Connect to AVN Analytics (connect.py, migration 120) *new*

The editor plugin's `POST /v1/connect` is public and lives on the **ingest** app, so connect is an
**exception to "one writer per table"**: both apps write `games`, `api_keys` and `connect_requests`.
It is kept safe by who writes what:

| Where | What it guarantees | Writes |
|---|---|---|
| `Connect.connect` (ingest) | one game per `(bundle_id, platform)` (check + create under the in-process lock); a new game and its first key are never visible half-made | `api_keys` row → `games` row (`approval = 'pending'`) → **last** the `connect_requests` row. Crash before the request row: a pending game nobody is asked about; the next connect finds it and returns it |
| `Connect.decide` (admin website, or ingest for the signed ntfy links) | one decision per request; the request is re-read under the lock and must be pending (approve may also reopen a denied one) | game rows (`approval`, `workspace_id`) and key rows (`revoked_at`) → **last** the `connect_requests` row. Crash in between: the games show the new state while the request still says pending; deciding again repeats the same writes |
| `Connect.connect`, a found game (ingest) | any approved or pending game gets its one key: the newest working key (`connect_key`), a new one only if it has none. No request, no alert. `dry_run` writes nothing | `api_keys` row only when the game had no working key |
| `Connect.close_key_requests` (both apps, at start) | the old `kind = 'key'` rows still `pending` become `closed` (`decided_by` system, reason in `decided_via`); safe to repeat | `connect_requests` rows, one audit row |
| `GameRecords.replace_key` (admin) | one new key and every older working key revoked, under the lock | new `api_keys` row first, then the revoked rows, then `bump_approval` |
| `Connect.edit`, `set_icon`, token make/revoke (admin) | name / bundle ID / workspace changes are checked together before any is written | `games` rows; `connect_tokens` rows (a new token and the old ones' `revoked_at` in one insert; the token text sits in the nullable `token` column, null for older tokens and set to null, then merged away, when a token is replaced or revoked) |
| `Storage.note_sdk` (ingest) | latest SDK and plugin versions per game; at most one write per game per minute | `game_sdk` (own table, never a row the admin writes) |

The one real cross-process hazard is both apps deciding the *same* request in the same few
milliseconds (a tap on the phone and a click in the website). `Connect._claim` narrows it without a
cross-process lock: the request is read again right before the decision row is written (it must be
byte-for-byte what the decider read, else 409) and right after (the winner's `decided_by` and
`decided_via` must be ours, else 409), and only then are the games and keys switched, so the
loser changes nothing; if switching fails the request row is put back. Two writes inside the same
few milliseconds can still both pass; the later one wins and the games follow it. The same applies
to the icon: `set_icon(expect=...)` re-reads the game and gives up (409) when its approval changed,
because a game's record is written whole and an icon write must not put an old approval back.
`bump_approval` (a `connect_state` row `approval_generation`) is written after every approval, key
revocation or restore, key delete and game delete, for the ingest process's key cache.
`games.approval` is `approved` for every game that existed before and for every game made in the
website; `pending` and `denied` games are left out of `list_games` and of `workspace_of_game`, so no
page, MCP key or NutBot tool reaches them. A denied game's keys are refused both because they are
revoked (`revoked_at`, listed in `connect_requests.revoked_keys` so an approval can restore them) and
because `authorize_ingest` refuses a denied game.

### 4.7 Transactions that go away with their modules (§2.6)

No ClickHouse mapping needed; listed so the inventory is complete.

| Where | What it does |
|---|---|
| analytics.py:440 `_insert_from_events`, `:474` `_advance`, `:580` `migrate_step`, `:609` `_swap`, `:654` `delete_facts`; the facts triggers on `events` | facts backfill, layout migration, swap, deletes |
| summaries.py:106 `_create`, `:265` `_clear_table`, the catch-up turns | summary (re)creation, cursors, stale triggers |
| activity.py:98 `_add`, `:215` `_sessions`; event_stats.py:65 `_add`; event_days.py:232 `_add`; player_lifetime.py:221 `add_rows` | summary rows |
| level_rows.py:317 `keep_archived_keys`, `:361` `_changes`, `:444` `_add`, `:526` `redecode_step`, `:736` `_keep_complete_part` | level attempt blocks |
| retention.py:103 `record_problem`, `:154` `_trim_replay`, `:219` `set_override`, `:251` `_record`, `:341` `_protect_sessions`, `:362` `_delete`, `:490` `_discard` | retention, archive parts |
| archive_rebuild.py:42 `_clean`, `:70` `_store`; event_archive.py:134 `stage` | archive rebuild staging |
| materialize.py:205 `retire_views_step` | draining retired prepared views |
| storage_report.py (slim + VACUUM) | SQLite disk reclaim |
| db_health.py:59 `record_checkpoint` | WAL checkpoint time |

---

## 5. Rules for whoever writes the code (phases 2 and 6)

1. A table's writer is the one named in its DDL comment. Another process that needs a change asks
   that writer (an API call or a queue row the writer reads), never inserts itself.
2. Keep `uvicorn --workers 1` for the admin and ingest apps (in-process locks). Scaling either out
   needs a different lock first.
3. Every multi-step change follows §4's order. New multi-step changes get a row in this file.
4. Reads that decide a write use `FINAL` and run inside the writer's lock.
5. Record inserts are synchronous (`async_insert=0`); only `events` uses async inserts (with
   `wait_for_async_insert=1`).
6. Tombstones need the full key of the row they delete (read it first).

---

## 6. Open questions for the owner

1. **Where does the experiments pass run?** Today the worker's `_experiments_turn` writes
   `experiments` (safety stops, time limits, bandit weights), `rc_versions` + `rc_audit` (the new
   version each of those publishes), `rc_requests` (accepted → live), `experiment_goals`
   (`reviewed_at`) and `experiment_agent_tasks`, all of which the admin app also writes. In
   ClickHouse two writers on these lose updates (a worker re-insert can put back a test the admin
   just paused) and can take the same `rc_versions` number. Options:
   (a) **run the pass in the admin app** (it already runs the planner loop) — every one of these
   tables keeps one writer; the worker keeps health sampling, costs are already admin;
   (b) keep it in the worker and route its changes through the admin app (an internal call);
   (c) keep it in the worker and split the columns it writes into tables of its own (doesn't work
   for `rc_versions` or a status change).
   Recommendation: (a).
2. **Ingest rate limit counter** (`api_keys.window` / `requests`, bumped per request inside a
   SQLite transaction). Recommendation: keep the per-key per-minute count in the ingest process's
   memory (it runs one process). A restart resets the minute's count. Alternative: a
   `SummingMergeTree` per key and minute, which costs a ClickHouse read and write on every
   request.
3. **Standard level mappings written by the ingest app.** `Storage.ingest` calls
   `map_standard_levels`, which writes `dictionary` and `standard_setup` (admin-owned tables) the
   first time a game sends level-shaped events. Recommendation: the ingest app only inserts
   events; the admin app does the one-time mapping the first time anyone opens the game's
   dictionary, Levels or Event setup (a quick `LEVEL_ANALYSIS` existence query). The mapping then
   appears when someone looks, not at the first event; nothing is lost because the mapping is
   applied at read time.
4. **Deleting a game.** Today its file moves to `data/deleted/` and can be restored by hand. In
   ClickHouse: (a) `ALTER TABLE events DETACH PARTITION` for each of the game's months (the data
   stays on disk under `detached/`, restorable by hand, removed by the owner like today's
   `data/deleted/`), or (b) `DROP PARTITION` (gone at once). Its per-game record rows
   (dictionary, saved groups, Remote Config …) can stay (invisible without the game row, and
   restored with it) or be tombstoned. Recommendation: detach, and leave the record rows.
5. **A crash between a test/audience/setting change and its new published version.** Example:
   `start` writes the test as running, then the crash happens before the new `rc_versions` row;
   the website says "running" but players are not served the test until the next publish. Today's
   transaction makes that impossible. Options: (a) the experiments pass compares the running and
   paused tests (and served settings and audiences) with the latest published snapshot and, when
   they differ, publishes a refresh as `system` with an audit row; (b) accept it (very rare: a
   crash in the few milliseconds between two inserts) and show it on the Tests page.
   Recommendation: (a), because it also repairs the same gap after an end, pause or weight change.

### Working answers (2026-12-07)

Until the owner says otherwise, the build follows the recommendation for each question above:
the experiments pass moves into the admin app; the ingest rate limit is kept in the ingest
process's memory; standard level mappings are filled by the admin app on first open; deleting a
game detaches its event partitions and keeps its record rows; the experiments pass repairs a
published snapshot that disagrees with what is running (fix-up version + audit row).


## Cutover operation

Use the **0.1.x** `python -m avn_analytics.ch.copy_records` and then `--verify-only` with all
app writers stopped, before deploying 0.2.0. The copier and every mixed-store path are removed
from 0.2.0. See [the deployment procedure](../../DEPLOYMENT.md#upgrading-from-01x).

Usage folding preserves a watermark so a crash and retry cannot double-count detail alongside
daily rows. Historical copied health rows retain their original sizes; current sizes come from
ClickHouse parts, with each game's size estimated by its share of the rows. From 0.2.1, game
deletion removes grants and keys, copies the game's events to `deleted_game_events` by month,
and removes its copied sorting keys from `events` before hiding the game. Per-game record rows
are retained. The owner can recover the events from `deleted_game_events`.
