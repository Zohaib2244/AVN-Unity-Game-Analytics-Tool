# Database health

ClickHouse holds every event and app record. Global admins read `GET /v1/db-health` through the
Status page. `ch/pages/health.py` reads disk capacity and active part and merge bytes from
`system.disks`, `system.parts` and `system.merges`. Monthly event parts are shared across games,
so per-game byte figures are estimates based on each game's share of event rows. Parts' row totals
may briefly include racing retries until a merge deduplicates them. Exact analytics counts use
`FINAL`. The initial Games list uses the latest saved sizes until its totals load.

The worker records one sample per game per UTC day in `db_health`, including receipt bounds and
ingest-tally arrivals. Its persisted Start/Stop control and heartbeat report actual acknowledgement,
last success and errors. A missing or stale heartbeat is unavailable. Host memory/load are read
from OS counters. `AVN_WARN_DISK_PERCENT` controls low-space warnings.

There are no WAL files, checkpoints, facts backlogs, summary cursors, disk slimming, retention,
archive parts or archive gateway. Every raw event is kept. Do not manually remove active or
detached ClickHouse data. The owner's one-time removal of obsolete databases is described in
[Upgrading from 0.1.x](../DEPLOYMENT.md#upgrading-from-01x).

The bundled ClickHouse image is pinned. Its system log tables have three-day TTLs; event data
has none. Event and ingest tally inserts flush about every 1.5 seconds with adaptive busy timeouts
disabled. The ClickHouse defaults still govern merge scheduling and retention of inactive parts
for crash recovery.
ClickHouse has no Compose memory/CPU cap; per-query reader limits protect interactive requests.
Measure normal and peak usage before choosing server resource caps.
