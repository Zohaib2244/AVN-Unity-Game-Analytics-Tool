# AVN Analytics admin website: data-read inventory

Branch perf/compact-facts. Code only; no data dirs read. All line refs are in `avn_analytics/` unless noted.
Routes are in `api.py` (`create_app`, `admin_api`); `website.py` only serves the SPA (`/assets`, index.html) and holds `website.overview` (called by `GET /v1/overview`).

## Conventions and shared mechanics

- Read mode `AVN_ANALYTICS_READ_MODE` default `facts` (`config`: `analytics_read_mode`). `insights.read_source()` returns FACTS / FACTS_TEXT when the game's facts are ready, else LEGACY (raw `events.payload` JSON). So "RAW" below is the fallback when facts are not ready, except where a function reads `events` directly (flagged RAW!).
- `prepared` mode is opt-in. It only covers four kinds in `views.py`: `summary`, `facets`, `players` (whole table, no search/conditions/metrics), `levels` (per-player contributions). Nothing else is ever PREPARED.
- `cached()` in api.py = `storage.reads` ReadCache (`readcache.py`), `AVN_READ_CACHE_SECONDS` default 60 s, 300 entries, key = (game, dictionary+fixes+thresholds fingerprint, parts). Level scans use `storage.scans` (60 s, 12 entries). A cache only helps repeat reads; the first read after 60 s pays the full cost.
- Rollup: `insights.scope_events(rollup=True)` reads `activity_hours` + live facts newer than `through` only when `insights.rollup_through` says exact: facts ready, NO player segment, `offset_minutes % 60 == 0`, whole-hour start/end bounds, no irregular times. Otherwise it silently falls back to a FACTS-RANGE copy of every event in range.
- Filters (`api.filters`, api.py ~968): env/version/build/country/platform (+ not_*) apply everywhere via `insights.where`. Install-source filters (`source`, `campaign`, `no_install_record`, `paid_installs`) and `player_group` chips become `segments` (segments.py): a `player IN (SELECT player FROM analytics_facts WHERE name=? ...)` subquery over ALL history (no date bound, and there is NO index on `name` anywhere: facts indexes are only `client_us`, `(player, client_us, event_id)`, `session_id`; raw `events` has only server_ts/client_ts). Any segment also disables the rollup.
- No index on `name`: every "name=X in range" read scans every fact of the range, not just X's rows. Ads/Acquisition/Performance/Levels-difficulty pay range-of-all-events even though they only want one event name.
- Caps: `MAX_FUNNEL_EVENTS` = `AVN_MAX_SCAN_EVENTS` default 5,000,000 (hard 400 "Too many events/Too much player history", not just slow); `views.MAX_PLAYERS` 100,000 (prepared Levels); `MAX_JOURNEY_EVENTS` 5000 (journey page); player_story LIMIT 20000; player_summary `MAX_ROWS` 120,000; `MAPPING_SCAN` 150,000; date range max 366 days (`day_range`, `bounds`).
- Cost key: C=constant, R=grows-with-range, H=grows-with-all-history.

Source classes: RAW, FACTS-RANGE, PER-PLAYER-REPLAY, SUMMARY, PREPARED, CACHE, SINGLE-PLAYER, REGISTRY-ONLY.

---

## Page: Home / app shell (Games list, Status)

| Route | Web caller | Chain to SQL | Source | Bounds / filters | Order? | Events relied on | Cost |
|---|---|---|---|---|---|---|---|
| GET /v1/overview?totals=false (then totals=true) | `app/session.tsx` (Home, Status, nav) | api.overview -> website.overview | totals=false: REGISTRY-ONLY + file stat. totals=true: RAW (`events`) + SUMMARY + FACTS-RANGE | No cache. Per game: `SELECT count(*) FROM events` (whole table), `max(server_ts)`, today count (server_ts index), `scope_events(yesterday..tomorrow, rollup=True)`, `count(*) FROM facts WHERE range AND NOT identified` | counts + distinct players | all events (DAU, anonymous), none by name | **H**: `count(*) FROM events` walks the smallest index of the whole table for every game on every Home load, uncached. Rollup for yesterday..tomorrow falls back to a facts scan when tz_offset is not a multiple of 60 (e.g. +330) |
| GET /v1/games/{id}/health/live | `app/live.ts`, `app/IngestMeter.tsx` (polled) | ingest_meter.ingest_meter | RAW (`events`, server_ts index, `json_extract(payload,'$.app_version')`) | last RECENT_MINUTES / HOURS window only | counts | none | C |
| GET /v1/games/{id}/health | `components/Activity.tsx` (Status, Game settings), Exports | storage.health | FACTS-RANGE (`RECEIVED` = event_id IN (SELECT event_id FROM events WHERE server_ts range)) | date range, filters honoured, uncached | counts | none | R |
| GET /v1/me, /workspaces, /games, /games/{id}, /sdk, /nutbot*, /team, /audit, /admin/analytics-worker (GET/PUT), /openapi.json, POST/PATCH/DELETE games, workspaces, keys, mcp-keys, icon, access, cost-settings (GET), analytics-thresholds, group-library (CRUD), highlights (CRUD), funnels (CRUD), dictionary/{name} (PUT/DELETE/confirm/mappings PUT), environment-fixes (POST/DELETE) | shell, Settings, Team, Keys, AgentAccess, NewGame, GameSettings | accounts/storage/registry or the game's small config tables | REGISTRY-ONLY | - | - | - | C |

## Page: Game overview (GameOverview.tsx, overview/*)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/summary | cached(kind "summary") -> insights.summary (insights.py:570) | SUMMARY (activity_hours rollup) when exact; else FACTS-RANGE copy via scope_events; PREPARED when read_mode=prepared (`views.answer`, worker runs `insights.summary` on a pinned snapshot). Also `count(*) FROM events WHERE range` (raw client_ts index, index-only) for `raw_events` | Range PLUS the previous equal period PLUS the 30 days before `end` (earliest = min(prev_start, end-30d)); all filters honoured, but any segment/non-whole-hour tz = scan | counts, distinct players, `min(first_ts)` per session for sessions; no order beyond session first | name only (`first_open` for new players, name for top events); no params | R (2x range+); falls to R-scan on segments / half-hour tz |
| GET /mappings/status | events.mapping_status -> events.mappings(detail=False, verdict=True) | FACTS-RANGE over the newest `MAPPING_SCAN`=150,000 rows (`ORDER BY client_ts DESC LIMIT`), Python json.loads per kind | newest 150k events, no date, no filters, uncached, early stop | none | LEVEL_ANALYSIS STATE/LEVEL_NUMBER, mapped events | C (cap 150k rows, but Python-side ~150k rows per overview open) |
| GET /dictionary | storage.get_dictionary | REGISTRY-ONLY | - | - | - | C |
| GET /nutbot/reports?pinned=true | nutbot_chats | REGISTRY-ONLY | - | - | - | C |
| GET /insights/facets (via filter bar, every page) | cached + views.answer(kind "facets") -> insights.facets_with_builds -> facets() + published_builds() | SUMMARY (rollup) else FACTS-RANGE group-by of all dimension combos; PREPARED in prepared mode | range only, unfiltered | no | none | R (two scans: facets and published_builds each call scope_events) |

## Page: Players (Players.tsx, players/*) and player view (player/*)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/players | cached("players") -> insights.players (insights.py:1510) -> `player_table` / `_player_rollup` (1367) or direct SQL; then `_with_values` -> player_chips.player_values; then `_player_listing` -> `_player_progress` | (a) default view (no search/rules, sort in table keys, whole-hour range, no segments): SUMMARY (activity_hours + activity_sessions, sessions crossing range edges or partly filtered are replayed from facts); PREPARED in prepared mode. (b) anything else (search, rule conditions, metrics, value sorts, segments/player_group chips, non-hour tz): FACTS-RANGE GROUP BY player with Python aggregate functions `average_session_length` / `total_session_length` stepping `SessionState` per event = PER-PLAYER-REPLAY of every event in range. Value sorts (campaign/earned/paid_back) fetch ALL player ids in range, then `player_values` in blocks of 5000 | Range; honours filters and segments; `search`/rules/metrics are per-event conditions via rules.py | Session length/status need per-session events (SessionState is order-independent, summary needs seq of session_end + client/server ts); the rest is counts/min/max | name IN (session_start, session_end, APP_ANALYSIS) params; LEVEL_NUMBER (highest level); user_id | (a) R but near-constant with rollup; (b) R with Python per event |
| (same) `_player_progress` | per 50 listed players: max LEVEL_NUMBER and last event (row_number window) over the range, `json_extract` | FACTS-RANGE restricted by player index | page only | last event = order | LEVEL_NUMBER, STATE | C-ish (50 players x range events each) |
| (same) `player_chips.player_values` | per listed player: ALL history, no date bound | FACTS via player index (SINGLE-PLAYER x 50) | all history of those players | no | ATTRIBUTION_ANALYSIS STATE=Install (CAMPAIGN/MEDIA_SOURCE), AD_ANALYSIS STATE=Revenue REVENUE, LEVEL_ANALYSIS BANNER_REVENUE, first_open; + cost service (HTTP, `costs.ensure`) | H per page but bounded by 50 players' own history |
| GET /insights/player-group-counts | cached -> player_chips.counts | FACTS-RANGE `DISTINCT player` over range, then `members()` per saved group = full-history segment subquery, `storage.scans` cache 60 s | all history per saved group, range only for the population | no | whatever chips test (ATTRIBUTION_ANALYSIS, AD_ANALYSIS, level, aggregates) | **H** (one all-history scan per saved player group, every 60 s) |
| GET /insights/player-chip-options | cached -> player_chips.options | FACTS full history: 5 queries `WHERE name=? AND STATE=? GROUP BY json param` | none | no | ATTRIBUTION_ANALYSIS (CAMPAIGN, MEDIA_SOURCE, STATE=Install), AD_ANALYSIS (FORMAT/Show, NETWORK/CREATIVE_ID/Revenue) | **H**: 5 full scans of all facts on every page open after cache expiry |
| GET /insights/catalog (also Levels PlayerGroups) | cached -> insights.catalog (833) | FACTS-RANGE: `GROUP BY name` plus `json_each(params)` explode of EVERY event in range, `GROUP BY name,key,value` | range, filters honoured | no | all names, all params | R, heavy (rows = events x params) |
| GET /insights/group-library?kind=players | group_library | REGISTRY-ONLY | - | - | - | C |
| GET /insights/story (PlayerView) | journeys.player_story (225) | SINGLE-PLAYER: events in range (LIMIT 20000) via player index + latest-info, latest session_start, DEVICE_ANALYSIS Snapshot lookups (player index, all time). Python `stories.story` chaptering | range per player; no filters | yes (story order) | all names; session_start params, DEVICE_ANALYSIS STATE=Snapshot, Labeler level_info (LEVEL_ANALYSIS) | C per player (<=20k rows) |
| GET /insights/journey (RawTimeline) | insights.journey (1797) | SINGLE-PLAYER paged 5000 (`id<=snapshot` pinned) | range per player | time order | all | C |
| GET /insights/player-summary | player_summary.player_summary (405) | SINGLE-PLAYER, 12 event names, ALL history (LIMIT 120,000 newest), plus min/max time over whole table (index) | none | needs order for installs/ads/levels Python summarize | LEVEL_ANALYSIS, AD_ANALYSIS (Revenue/Show/Failed), ECONOMY, POWERUP, PLAYER, SCREEN, TUTORIAL, IAP, APP, ATTRIBUTION, REMOTE_CONFIG, first_open | C per player |
| GET /insights/device-specs | device_specs.for_player (external Wikipedia lookup, small player query) | SINGLE-PLAYER + network | - | - | session_start device_model | C |
| (Players page) highlights GET, group-library | registry | REGISTRY-ONLY | - | - | - | C |

## Page: Levels (Levels.tsx, levels/*)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/levels | journeys.level_progress (1395) -> `_level_scan` (1106) -> `_scan_levels` (1133) -> `scanned_players` + `player_rows` (634) or raw `_histories`/`_first_sessions`; `player_levels` (727) per player; `render_levels` | PREPARED (views kind "levels": worker keeps per-player contributions in `analytics_parts`, incremental by facts id) in prepared mode, with `Prefer: respond-async` 202; else CACHE (`storage.scans`, 60 s) over PER-PLAYER-REPLAY: for scope=all, every active player's ENTIRE history up to range end (history filtered only by env/platform), read in batches of 200 players, ordered by (player, time), replayed in Python (`player_levels`, `_player_transitions`, `_Features`) | Range selects players; their history is unbounded back in time. Honours env/version/build/country/platform; segments/player_group are applied to `selected` rows only; hard cap MAX_FUNNEL_EVENTS (5M) -> 400 "Too much player history"; `total > MAX` -> 400 "Too many events in this range". Optional `AVN_SCAN_PROCESSES>1` spreads it (parallel_levels). `scope=first_session` reads only players whose first event is in range, whole history of those | YES: strict per-player time order (attempts, last action, exits, came-back-later, power-up/ad adjacency, completion seconds) | LEVEL_ANALYSIS STATE (Started/Restarted/Completed/Failed), LEVEL_NUMBER (any param matching "level"), AD_ANALYSIS STATE=Show (FORMAT, PLACEMENT), POWERUP_ANALYSIS STATE=Used (POWERUP), APP_ANALYSIS STATE (Background, Launch), session boundaries, seq | **H** (scope=all) / R-history |
| GET /insights/levels/features | journeys.level_features -> same `_level_scan` | same scan, `render_features` | same | same | same | same (shared scan, so free if /levels was just read) |
| GET /insights/levels/players (drill, limit up to 2000) | journeys.level_players -> same `_level_scan(level=...)` -> `players_in_group` | same scan (shared); in prepared mode only that level's groups are read from `analytics_parts`/level_views | same | same | same + last-action / cause text (Reader) | same |
| GET /insights/levels/difficulty (only when "everyone") | cached -> level_difficulty.find -> level_attempts._build | FACTS-RANGE with json_extract: LEVEL_ANALYSIS STATE=Started in range -> temp att_started (LIMIT MAX_ATTEMPTS) grouped by ATTEMPT_ID; then att_events = LEVEL_ANALYSIS Completed/Failed/Left/Choice and AD_ANALYSIS Show with `client_ts >= start` and NO upper bound, matched by ATTEMPT_ID | range start..now; filters honoured | joins by ATTEMPT_ID, no per-player ordering | LEVEL_ANALYSIS STATE, ATTEMPT_ID, LEVEL_NUMBER, SECONDS, MOVES_LEFT, REVIVES, REASON; AD_ANALYSIS Show | R (3 scans of the range; ends unbounded to "now"), cached 60 s |
| GET /insights/facets (LevelCompare) and 2x /insights/levels?app_version=A/B | as above | as above: two extra full level scans (one per compared version) | | | | 2 x level scan |
| GET /insights/summary (prefetch) | | see Overview | | | | R |
| POST /insights/player-groups (PlayerGroups.tsx) | cached -> player_groups.compare (124) | PER-PLAYER-REPLAY: candidate players (range, `DISTINCT player`, cap MAX_PLAYERS 100k -> 400), `group_firsts` = min time per candidate over ALL history (player index), then every event of those players in [start, end+window_hours] in Python with `Reader.level`, `_add_player`; cap MAX_FUNNEL_EVENTS; `saved_groups` mode adds `player_chips.members` per group = all-history segment scans | range + follow-up window; env filters apply to history; honours filters/segments | YES (behaviour then outcome within window) | any event rules (user-defined behaviour/outcome), LEVEL_ANALYSIS level_info | R + H (all-history min per player, segment membership) |
| GET /insights/catalog | see Players | | | | | R heavy |
| GET /insights/group-library | registry | REGISTRY-ONLY | | | | C |

## Page: Sessions (Sessions.tsx)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/sessions | cached -> session_report.report (292 lines) -> `_read`, `_tally`, `_delivery` | PER-PLAYER-REPLAY (per-session): FACTS-RANGE of range +/- 1 day, every identified event, `SessionState.add` in Python per event, then summarise. Plus RAW: `_delivery` queries `events` (LEGACY source) `json_extract(payload,'$.delivery')` over the range; with tally available it reads only `session_end` events, but when any filter other than platform/app_version is on (`_tally` returns None) it reads EVERY event's payload JSON in the range. `ingest_tally` table (REGISTRY-like small) for delivery counts | range +/- 1 day; honours all filters; segments not applied on the RAW `_delivery` path (legacy where does apply) | per session, order-independent (SessionState "in any order") but needs session_start/session_end/seq/APP_ANALYSIS params; Launch PREV_EXIT/PREV_EXIT_REASON | session_start, session_end (reason, duration_seconds), APP_ANALYSIS Launch (PREV_EXIT, PREV_EXIT_REASON, PREV_EXIT_AD), seq | R (Python per event; no rollup used; `activity_sessions` is NOT used here although it holds the same session-level inputs) |

## Page: Dictionary (Dictionary.tsx, dictionary/*) and Event setup (EventSetup.tsx, event-setup/*)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/events | cached -> events.overview (84) | SUMMARY: `event_stats.name_totals/name_players/param_totals` (all-time) + `scope_events(rollup)` for range per-name counts/sessions/series; falls to FACTS-RANGE when rollup inexact (segments, half-hour tz, non-whole-hour); `database_bytes` file stat | all-time totals + range; filters honoured | no | names, param keys/types | R (rollup) / near-C |
| GET /insights/events/detail?name= | cached("event_detail") -> events.detail (267) | FACTS-RANGE for one name: `scope_events(only=name)` (no rollup, scans range), `json_each(params)` explode of that name's events in range, samples query; PLUS `versions` = `SELECT version, count(*), count(DISTINCT player) FROM facts WHERE name=? GROUP BY version` over ALL history, and `SELECT 1 FROM events WHERE name=? LIMIT 1` (no name index) | range for most; ALL history for per-version table and existence check; filters honoured for range parts only | no | one name, all params | **H** (all-history scan with name filter per click) + R |
| POST /insights/events/activity | events.activity (216) | FACTS-RANGE (3 queries: active players, totals, per day) | range, filters+player_group+condition tree | no | one name + param conditions | R. NOT called by any web page (NutBot/MCP) |
| GET /dictionary/discovery | insights.discovery (870) | SUMMARY (event_stats) | all time | no | all names/params | C (not called by web pages found) |
| GET /dictionary/drafts, /mappings/preview, /mappings (Event setup), /mappings/status | events.mappings(detail=True) | `SELECT DISTINCT app_version FROM facts` (ALL history, full scan, no cache); `name_totals/param_totals` SUMMARY; param examples from newest 150k rows; the meaning pass over newest 150k rows (Python json.loads per row, `labeler.level_info`, `_canonical_match`) | newest 150k + one all-history DISTINCT | no | LEVEL_ANALYSIS and mapped events | **H** (DISTINCT version scan) + C (150k cap) |
| POST /dictionary/import/prepare, /import, /imports, /undo | dictionary_import._read -> event_stats.name_totals | SUMMARY + registry | - | - | - | C |
| GET /standard (event-setup StandardNotice) | avn_events_standard.game_version | RAW (`events` newest 5000 by rowid, `json_extract(payload,'$.standard_version')`) | newest 5000 | no | - | C |
| GET /dictionary, workspaces standard | registry | REGISTRY-ONLY | | | | C |

## Page: Ads (Ads.tsx, components/AdWidgets.tsx; also embedded on player view)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/ads/revenue (group_by=network / format / day) | cached("ad-revenue") -> ads.revenue (148) -> `_ad_events` (101) | FACTS-RANGE: temp table `ad_events` = every `name='AD_ANALYSIS'` row of range (scans all events of the range, no name index) with ~18 `json_extract` params; aggregates in SQL/Python | range; filters honoured (segments too); optional `player` | no (sums/counts; some per-session/level aggregations) | AD_ANALYSIS STATE (Show/Revenue/Failed/LoadFailed/Blocked/Clicked), FORMAT, NETWORK, PLACEMENT, REVENUE, REASON, ERROR, CREATIVE_ID, LEVEL_NUMBER, SECONDS_ON_SCREEN | R |
| GET /insights/ads/states, /failures, /failure | cached -> ad_report.states/failures/failure | same temp table, per call | same | no | same | R (separate scan per widget; 5-6 range scans per page open) |
| GET /insights/ads/placements, /creatives | cached -> ads.placements / creatives | same | same | no | AD_ANALYSIS PLACEMENT, CREATIVE_ID, REVENUE | R |
| GET /insights/ads/delivery | ads.delivery | same | same | no | AD_ANALYSIS | R. NOT called by any web page |
| Player view ad widgets | same routes with `player=` | FACTS-RANGE restricted by player index? (adds `player=?` to a range scan, so still range-bound, not index-driven) | | | | R |

## Page: Acquisition (Acquisition.tsx, acquisition/*, InstallSource component)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/acquisition?group_by= (also called twice by `components/InstallSource.tsx` for campaign + media_source menus) | cached -> acquisition_report.report (129) -> acquisition._load (38) | FACTS: (1) existence probe `SELECT 1 WHERE name=ATTRIBUTION LIMIT 1` (cheap when present); (2) cohort = first_open in range; (3) LEFT JOIN subquery over ALL history `WHERE name=ATTRIBUTION AND STATE='Install' GROUP BY pid` (full facts scan, no date bound); (4) temp `activity` = EVERY event of every cohort player over ALL time via player index, grouped by player+day (ad revenue, banner revenue, highest level completed, IAP clicked) = PER-PLAYER over full history; (5) min/max time (index) | cohort days = range (UTC days), filters honoured (campaign filter via segment is ignored? `where` applies to the cohort only); cost HTTP (`costs.ensure`, 3 h cache) | day-level, no ordering | first_open, ATTRIBUTION_ANALYSIS (STATE=Install, MEDIA_SOURCE, CAMPAIGN, CHANNEL, AD, SITE_ID, AF_STATUS, CLICK_TIME), AD_ANALYSIS Revenue/REVENUE, LEVEL_ANALYSIS BANNER_REVENUE + Completed LEVEL_NUMBER, IAP_ANALYSIS Clicked | **H** (full scan for attribution join, plus full history of every cohort player) |
| GET /insights/acquisition/cohorts | acquisition_report.cohorts -> same `_load` | same | same | | same | H |
| GET /cost-settings | costs.settings | REGISTRY-ONLY | | | | C |

## Page: Performance / Where it breaks (Performance.tsx, performance/*)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/performance | cached -> segment_performance.report (190) -> stability._launches, ads._ad_events, `_device_table` -> stability._device_tables | FACTS-RANGE: temp `launches` (APP_ANALYSIS STATE=Launch in range) + `ad_events` (AD_ANALYSIS in range) = two scans of the whole range; then per launching/ad player: latest DEVICE_ANALYSIS snapshot (TIER, RAM_MB) and latest session_start device_model/os_version over ALL history via `player IN (SELECT ...)` + `max(time)` group by | range; filters honoured | latest-per-player (max) only | APP_ANALYSIS Launch (PREV_EXIT_REASON, PREV_EXIT, PREV_EXIT_AD), AD_ANALYSIS Show/Failed, DEVICE_ANALYSIS (TIER, RAM_MB, STATE=Snapshot), session_start (device_model, os_version), country | R + H (all-history device lookups for every player seen) |

## Page: Who stays (WhoStays.tsx, stay/*)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/separators?outcome=&window_days= | cached -> separators.analyse (161) | FACTS: cohort = first_open players in range (cap 100k); `SELECT 1 ... STATE='Purchased' LIMIT 1` probe (full scan when no purchase exists); per cohort player first-N-days events via player index (join `sep_cohort`), later day-N presence, `max(time)` over table, `_device_tables` all-history per cohort player, ATTRIBUTION Install lookup all-history per cohort player | cohort window = range; filters honoured | per-player early window and "day N after first open" tests (time-of-day compare) | first_open, every name+STATE in first window (MAX_KEYS 80), IAP_ANALYSIS STATE=Purchased, DEVICE_ANALYSIS, session_start device, ATTRIBUTION Install | R + per-player history (H-ish, bounded per player) |

## Page: At risk (AtRisk.tsx)

| Route | Chain | Source | Bounds / filters | Order? | Events | Cost |
|---|---|---|---|---|---|---|
| GET /insights/churn-risk | cached -> churn_risk.at_risk (231) -> `_scan` (84, via `storage.scans`) + `_missing_early` (161) | FACTS ALL HISTORY: `SELECT max(substr(client_ts,1,10))` plus `SELECT player, day FROM facts WHERE name='session_start' AND identified AND [0001-01-01..9999-12-31] GROUP BY player, day ORDER BY player, day`, Python per player (median gap, `classify`); `_missing_early` reads `SELECT max(...) FROM events` (RAW whole-table max, no index use via substr -> full scan!), then `separators.analyse` for the last 90 days, then first-day events per at-risk player | NO date param on the route; always whole history; excludes test envs only; 60 s caches | per player day-set (gap median; order by day) | session_start only for the scan; separators for notes | **H**: full-history facts scan every 60 s. `SELECT max(substr(client_ts,1,10)) FROM events` is a full RAW table scan (substr defeats the index) |
| GET /insights/churn-risk/export | same with everything=True (MAX_EXPORT 50k) | same | | | | H, uncached download |

## Page: Live events (LiveEvents.tsx)

| Route | Chain | Source | Bounds | Order? | Cost |
|---|---|---|---|---|---|
| GET /events/live | live_tail.tail | RAW (`events`, rowid cursor, `json_extract(user_id/device_id)` for a player filter, first look scans newest 50,000 rows) | `after` cursor, limit<=200 | rowid | C (<=50k rows for player-narrowed first look) |

## Page: Exports (Exports.tsx)

| Route | Chain | Source | Bounds | Cost |
|---|---|---|---|---|
| GET /export | exports.build_export | RAW: full `events.payload` for the range (server_ts or client_ts basis), written twice (JSONL.gz + Parquet), single slot semaphore | range + filters | R, deliberate download; `/health` for preview counts (see Home) |

## Page: Game settings / version data (GameSettings.tsx, VersionData.tsx)

| Route | Chain | Source | Cost |
|---|---|---|---|
| GET /versions | cleanup.versions | FACTS full table: `GROUP BY app_version`, `count(DISTINCT player)`, `min/max(client_ts)`; uncached | **H** (full facts scan on opening the "Data by version" fold, managers only) |
| GET /environment-fixes | insights.environment_fixes (1885) | RAW: `FROM events GROUP BY reported environment, json_extract(app_version), json_extract(build)` over the WHOLE table with `count(DISTINCT PLAYER)` (PLAYER expression = coalesce of two json_extracts), uncached | **H**, the worst constant-per-open raw scan on the site |
| GET /health, /health/live | see Home | | R / C |
| GET /cost-settings, /keys, /analytics-thresholds, /access | registry | REGISTRY-ONLY | C |
| POST /versions/delete | cleanup.start | background delete (write) | - |

## Routes with no web caller (exist for NutBot, MCP or tests)

`POST /insights/funnel` (insights.funnel, RAW/facts range with MAX_FUNNEL_EVENTS), `POST /insights/journeys`, `POST /insights/journeys/players` (journeys._player_flows: the worst replays; reads `events` RAW with `json.loads` per event and `PLAYER/SESSION` json_extracts, `count(*) FROM events WHERE range` cap 5M, always LEGACY), `GET /insights/retention` (insights.retention), `GET /insights/ads/delivery`, `POST /insights/events/activity`, `GET /dictionary/discovery`, saved `GET/POST /insights/funnels`. `journeys._player_flows` ignores `read_source` entirely (always raw `events`).
Important for "which paths are website-only": the NutBot tools and MCP server call many of the same modules (insights, journeys, ads, acquisition, stability, systems, level_attempts), so any rebuilt summary should be reachable from those too.

---

## Ranking (website routes, worst first)

1. `GET /insights/levels`, `/levels/features`, `/levels/players` (+ LevelCompare x2 + difficulty): PER-PLAYER-REPLAY of every active player's whole history; hard 400 at 5M events. Needs order.
2. `GET /insights/acquisition` and `/acquisition/cohorts` (+InstallSource x2): full-table scan for the Install join + every event of every cohort player over all time. Needs only per-player-per-day sums, no order.
3. `GET /insights/churn-risk` (+export): all-history `session_start` per (player, day) scan + a RAW whole-table `max(substr())` scan. Needs only the set of active days per player.
4. `GET /insights/players` non-default shapes (any segment/player_group chip, search, rules, metrics, value sort, half-hour tz): FACTS-RANGE with a Python `SessionState` aggregate per event.
5. `GET /insights/sessions`: per-event Python `SessionState` replay for range+/-1 day, plus a RAW payload scan for delivery when filters are on.
6. `POST /insights/player-groups`: per-player replay with all-history first-seen and segment membership.
7. `GET /insights/performance`, `/ads/*` (5-6 range scans per Ads page), `/levels/difficulty`: FACTS-RANGE scanning the whole range to find one event name; no name index.
8. `GET /insights/catalog`: json_each explosion of every event's params in range.
9. `GET /player-chip-options`, `/player-group-counts`, `/events/detail` (versions table), `/mappings` (DISTINCT version), `/versions`, `/environment-fixes`, `/overview?totals=true` (`count(*) FROM events`): unbounded all-history scans on page open.
10. `GET /insights/separators`: cohort-bounded but reads each cohort player's history.

## Surprises

- Segments (source/campaign/paid_installs/player_group) are all-history subqueries with no index on `name`, and they disable the hourly rollup, so adding a Players-page chip or install-source filter turns a rollup read into a full-history scan plus a range scan.
- Rollup also silently falls off for any tz_offset not divisible by 60 (India +330, Nepal +345) or non-whole-hour bounds: a large share of real users gets the slow path.
- `GET /environment-fixes` and `churn_risk._missing_early` read the raw `events` payload over the whole table with no cache; `overview(totals=true)` does `count(*) FROM events` for every game on every Home load.
- `activity_sessions` is used only by Players; the Sessions page (which needs the same session inputs) replays every event.
- `journeys._player_flows` (funnel/journeys API, not on the website) always reads raw `events`, ignoring facts.
- The Ads page issues about 6 separate range scans of AD_ANALYSIS via a no-name-index range scan.
- `prepared` mode covers only summary, facets, players (default shape) and levels; everything else gets no benefit.
