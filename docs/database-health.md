# Database health

Global admins see **Databases** on Server status and can read the same data from
`GET /v1/db-health`. The database list covers every workspace, including archived games.
A card on Games links to Server status if one of its platform variants has a warning.
The admin site refreshes open views every 30 seconds.

- File and WAL sizes come from filesystem metadata. Server disk space is for the filesystem
  containing the data directory. Linux memory and load are host readings. The worker job and its
  elapsed time come from the worker's registry heartbeat.
- The first successful worker measurement for a game each UTC day is kept. It includes SQLite
  reusable pages and bytes, the raw event and facts ID high-water marks, accepted events so far
  that day, the oldest and newest server receipt times, and each registered summary's lag in
  facts IDs. ID high-water marks are approximate counts if rows were removed or IDs have gaps.
- Events/day averages accepted arrivals over up to seven complete UTC days preceding the
  sample. Days of data counts calendar days between the first and last stored arrivals, inclusive.
  The worker looks at index endpoints and the small ingest tally with a short SQLite lock wait
  and read deadline. An interrupted tally is shown as unavailable. Per-table sizes are shown as
  **Table sizes not measured yet**. Running `dbstat` would walk the database.
- Disk trends use the sampled file plus WAL size across the last seven days. Growth is the
  difference between the earliest and latest samples divided by the number of UTC days between
  their dates. The disk-full
  estimate divides live disk space by the sum of observed game growth rates when that sum is
  positive. Games with fewer than two samples, or disk use outside the game files, contribute
  no growth data. Ordinary WAL truncation and manual compaction can change the estimate.
- Summary warning minutes are estimated from the lag in facts IDs divided by the recent facts
  arrival rate. Two indexed facts near the end of the ID range supply the rate. When both have
  the same receipt time or the rate is unavailable, the table still displays the facts backlog.
  Disabled summaries are excluded from warnings, and so is a backlog of up to the worker's
  catch-up threshold (`summaries.CATCH_UP_ROWS`): below it the worker leaves the summary to the
  readers' live tail on purpose, which is normal for small games. The lag and rate are measured
  again every `LAG_SECONDS` (10 minutes) during the day, so the backlog a new release builds in its
  first hours clears from the warnings as it is built (`lag_measured_at`); the other figures stay
  the day's first sample.
- The API returns successful full checkpoints recorded by owner storage maintenance when available.
  The worker checkpoint guard can publish the same timestamp with `db_health.record_checkpoint`.
  SQLite background checkpoints and raw storage retention have no telemetry source in this
  workstream.

Warnings are evaluated at read time. The defaults are WAL over 1,024 MiB, disk free below
15%, and an enabled summary estimated to be over 30 minutes behind. Configure them in the
admin service with `AVN_WARN_WAL_MB`, `AVN_WARN_DISK_PERCENT`, and `AVN_WARN_LAG_MINUTES`.
