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
- Disk trends use the sampled file plus WAL size across the last seven days. Once retention has
  removed events, the growth estimate subtracts reusable pages so it counts growth in occupied
  space. Growth is the difference between the earliest and latest samples divided by the number
  of UTC days between their dates. The disk-full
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
  SQLite background checkpoints do not report a full-checkpoint timestamp.

Warnings are evaluated at read time. The defaults are WAL over 1,024 MiB, disk free below
15%, and an enabled summary estimated to be over 30 minutes behind. Configure them in the
admin service with `AVN_WARN_WAL_MB`, `AVN_WARN_DISK_PERCENT`, and `AVN_WARN_LAG_MINUTES`.

## Raw event retention

Retention is off by default. To keep 45 days of raw history in SQLite, set
`AVN_RAW_RETENTION_DAYS=45` and `AVN_ARCHIVE_DIR` in both the admin and worker environments.
Mount the archive in both services and create a file named `.avn-archive` inside the mounted
directory. Leave the marker off the underlying mountpoint so a dropped mount cannot redirect the
archive to local storage. The worker needs write access and the admin needs read access.
A global admin can override the window in
**Game settings → Raw event retention**. A blank value inherits the server default and 0
disables retention for that game. A missing marker, an unwritable directory, or timed-out
archive I/O pauses retention and leaves the pending events in SQLite. The worker logs the
pause when the reason changes and reports it in Databases.

The worker chooses events by UTC server receive time and keeps events at the cutoff. Its clock
can advance at most one day beyond the newest live receipt. A dormant game needs a more recent
receipt before that limit can move. Each
game and receive month has its own directory of immutable, Zstandard-compressed Parquet parts.
A part contains the full stored event JSON and its original facts ID. The worker writes a
temporary file on the archive filesystem, syncs it, and reopens it there to check its row
count and SHA-256 before publication. It renames the verified part and syncs the directories
before any deletion. It records verification and the file identity in SQLite, checks the
identity on middle windows, and verifies the whole file again before the final window. Network
filesystem operations run in a subprocess, with up to five seconds for each worker operation
and fifteen for writing and verifying a part. A part write cut off at its deadline leaves a
`.part-*.tmp` file, which the next write for that game removes.
Historical reads use the request's read budget; exports, which have none, allow 60 seconds. The
worker
holds no SQLite transaction during these operations. It can continue handling other games
even if a hard mount leaves the subprocess waiting in the kernel.
It commits deletions in adaptive windows of at most 256 rows, targeting 250 ms of write
time, with the standard worker pause and WAL checkpoint between turns. Commit latency depends
on the storage device. A persisted part plan lets the worker resume before or after publication,
and a committed prefix lets it resume partway through deletion. Once SQLite deletes an event,
the archive is its only full copy. Back up the archive together with the game database and
preserve its paths. The archive contains the same identifiers and parameters as the raw game
database. A pre-retention release can open a game after rollback, with partial raw history.

**Databases** reports the latest archived UTC month, cumulative rows deleted, the oldest live
receipt, and archive or rebuild problems. The player's raw timeline and exports read archived and live events in one
snapshot. Exports use the chosen client or server clock, independently of the archive's
receive-month partition. When a required part is unavailable, the timeline and export include
the events still in SQLite and say “Older events are archived and the archive is not
reachable.” Timeouts and damaged parts have their own messages. The export records the note
in its manifest and analysis guide. Live-only calculations disclose their reduced range.
Lifetime questions that require the missing facts report that they are unavailable.
Live-only reads start after the last archived receive time. An archived event whose device
clock ran ahead of that time is left out of them rather than moving every live day out of
reach.

Retention waits until every registered summary has covered the batch. It deletes the raw and
facts rows together, preserving summary cursors and the inputs needed to replay activity
sessions or level hours when late facts arrive. Replay rows for old inactive sessions are
packed in compressed local blocks after a seven-day grace period beyond the retention cutoff.
Archived IDs deduplicate retries for 90 days from their deletion, so any retention window
still deduplicates. A summary version change stages
verified archive parts locally and replays them in facts-ID order. Staging copies the archived
facts back into the game database on local disk until the rebuild finishes and the copy is
removed in short steps, so plan free space for the game's archived facts during a rebuild.
Other summaries continue
while a rebuild is waiting for the archive. A facts layout migration continues to require a
full-history restore for that game. The worker and other games remain available. Version
deletion also requires full history because it invalidates summaries.

TODO before the next facts layout bump: `insights._facts_variant` and
`analytics.time_column` assume layout 2. A layout 3 must extend both, and an archived game must
either rebuild its facts from the archive parts or keep waiting for a restore.

A pending part whose source or cutoff changed can be replanned. The owner can discard a plan
with zero committed deletions using `storage_report --game ID --discard-retention-plan --yes`.
A part damaged after some of its events were deleted stops retention for that game, and
Databases reports the damaged part. Those deleted events exist only in the damaged file. After
trying to restore the file from a backup, the owner can run
`storage_report --game ID --seal-damaged-retention-plan --yes`. It seals the part at its
committed deletions and records them as lost in Databases. The events still in SQLite are
planned again. Verified files stay immutable.

### Return freed space to the filesystem

With the game services stopped and the data directory set to the intended installation, the
owner can run:

```sh
python -m avn_analytics.storage_report --game ID --enable-incremental-vacuum --yes
```

The command checkpoints the WAL, switches briefly to rollback-journal mode, rewrites the
database with SQLite `VACUUM`, and restores WAL mode. It holds the database write lock for the
entire rewrite. Allow a maintenance window sized for the whole file and up to twice its size
in free temporary disk space. The conversion took 0.38 seconds on a 76 MB synthetic database
on a RAM-backed filesystem. Actual time depends on database size and disk. The command is
idempotent.
It keeps the existing database in place, avoiding a file swap while WAL or live connections
can reference it. Subsequent retention turns reclaim free pages in small
`PRAGMA incremental_vacuum` steps when at least 64 pages and more than 1% of the database
are free.
