# Phase 6 non-page event-reader inventory

Base: `ch/main` at `9169b71`. Scope: exports and shared/worker/maintenance code. Remote Config,
audiences, experiments, experiment_stats and experiment_ai do not exist on this base: their
feature branch is unmerged, so no code is brought in for them.

The inventory used `rg` for `read_source`, `facts_source`, `activity.`, `event_stats.`,
`event_days.`, `player_lifetime.`, `player_reads.`, `level_rows.`, plus SQL reads of `events` and
summary tables. The dispositions below cover the matching modules and the extra raw readers.

| Modules / entry points | Disposition |
| --- | --- |
| `exports.build_export` | Added native ClickHouse JSONEachRow/Parquet streams; dispatch on `AVN_READS` and configured connection. App records come from the selected records store. Shared ZIP metadata and documents; no SQLite event/summary reads when both stores have moved. |
| `materialize.describe`, `Worker._work`, `_refresh_pending`, `_between_turns` | No SQLite fact status, backlog, retention-settings lookup, summary work or WAL checkpoints for the ClickHouse event store. Database-health sampling, worker control and heartbeat continue through the existing records paths. During dual-write, the SQLite worker still maintains the SQLite side for comparisons. |
| `storage_report` | Added read-only native event-count/part-size report and CLI dispatch. Reject SQLite-only maintenance flags before file access. |
| `costs` | Already uses the records store for campaign costs, versioned install counts, fetch status, game settings and goals; reads no events or SQLite summaries. No change needed. |
| `acquisition_report` | Already accepts a cohort loader; `ch/pages/acquisition.report/cohorts` supplies its ClickHouse loader, then shares cost/return calculations. No independent event read remains in this module. |
| `db_health` | Already uses ClickHouse parts/events/ingest tally for measurements when records and events have moved, storing samples in the records store. Covered again by the worker's no-SQLite test. No change needed. |
| `usage` | Already uses the records store for detail, folding and totals; reads no game events or summaries. No change needed. |
| `storage` | Minimal shared `clickhouse` connection binding added, independent of records selection. Event ingestion/installation and SQLite compatibility code remain until cutover. Game details, deletion and records already have ClickHouse-store paths; health is a page read handled by its route. |
| `player_summary` | Page already dispatches to `ch/pages/players_summary`; shared `answer` and cost calculations need no new event access. |
| `insights`, `events`, `ad_report`, `ads`, `acquisition`, `churn_risk`, `device_specs`, `ingest_meter`, `journeys`, `level_attempts`, `level_difficulty`, `level_exits`, `player_groups`, `segment_performance`, `session_report`, `stability`, `stories`, `systems`, `separators`, `website` | Page and/or tool computations: existing `ch/pages` ports and separate page/tool branches own their dispatch and remaining readers. No edits here. |
| `dictionary_import`, `player_chips`, `game_setup` | Explicitly assigned to the parallel pages branch, including cost/churn chips, dictionary import and setup/data-health pages; tool dispatch belongs to the later NutBot/MCP branch. No edits here. |
| `live_tail`, `avn_events_standard.game_version`, `cleanup` | Live events, Event setup version discovery and Game settings Data actions: SQLite readers/actions found and reported to the parent for the pages branch. No edits here. |
| `counting`, `compare`, `player_tools`, `nutbot*`, `mcp*`, `bounded` | NutBot/MCP/tool scope, excluded from this branch. |
| `conditions`, `rules`, `segments` | Shared SQL builders used by the SQLite readers; equivalent interpretation lives in `ch/filters`. Kept until SQLite paths are removed. |
| `analytics`, `summaries`, `activity`, `event_stats`, `event_days`, `player_lifetime`, `player_reads`, `level_rows`, `parallel_levels` | SQLite summary machinery and readers to be deleted at cutover, not ported as new kept summaries. Their page/tool consumers must use their ClickHouse equivalents. |
| `retention`, `event_archive`, `archive_io`, `archive_rebuild`, `history`, `walguard`, `longreads`, `readbudget`, `readcache` | SQLite archive/retention/read machinery, deleted at cutover. No new CH equivalents needed. Worker and export paths bypass it for CH events; `history.for_game` is called by NutBot and belongs to its later port. |

`Storage.clickhouse` is its own small commit so other branches can use it without absorbing the
export/worker implementation. No UI or page-route code changed.
