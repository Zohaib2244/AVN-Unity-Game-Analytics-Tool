# Analytics pipeline

Unity batches enter `POST /v1/events`. Validation and API contracts stay the same. ClickHouse is
required: storage failures return 503 so the SDK can retry. Known event IDs and duplicates within
a batch are removed before inserting; `ReplacingMergeTree` and exact `FINAL` reads cover races.
Async event inserts wait for a durable flush, with a fixed busy timeout of about 1.5 seconds.
App-record writes are synchronous (`async_insert=0`).

All pages, NutBot tools, MCP reads and exports read ClickHouse directly. `ch/filters.py` binds
values and applies dictionary mappings, environment fixes, segments, player groups and viewer
offsets at read time. Raw events never change when an interpretation setting changes. No event
TTL, retention service, archive, derived summary, facts migration or scan process pool remains.

`ch/pages/` implements dashboards; `ch/tool_reads.py` connects agent tools to those reads.
`insights`, `session_report`, `journeys`, `stories`, `rules` and related modules retain wording,
validation, session/level walks and pure helpers. Levels still replays bounded per-player input;
this deliberate exception and other answer differences are pinned in
[DIFFERENCES.md](clickhouse/DIFFERENCES.md).

Every query uses a read-only user, unique query ID, time/memory/row limits and cancellation.
`bounded.answer` translates query-limit failures into `available: false`, reason and hint for
tools. Ranges are no longer cut to a configured number of days. Player listings keep stated,
repeatable hash samples where applicable; behavior sequences are computed for everyone in SQL.

The worker (`python -m avn_analytics.materialize`) samples one game's database health per turn,
once per UTC day, and maintains its heartbeat/control records. Admin Start/Stop persists; only a
matching acknowledgement means stopped. Events and reads work while the worker is stopped.
App-record ownership, locks and visible-last write order are in [RECORDS.md](clickhouse/RECORDS.md).

Tests run an isolated temporary ClickHouse server. Ten `tests/golden/*.json` files pin the frozen
SQLite answers on `tests/golden/games.jsonl.gz`; `golden()` loads them, `differences` compares
structures and documented settled normalisers allow only intended changes. They never execute
SQLite. API, record-write, worker, filter, browser and export tests complement those fixtures.
See [DEPLOYMENT.md](../DEPLOYMENT.md#upgrading-from-01x) for the 0.1.x cutover sequence.
