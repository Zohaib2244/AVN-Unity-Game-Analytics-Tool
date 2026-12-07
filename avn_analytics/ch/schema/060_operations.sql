-- Usage analytics, database health samples, worker control and status, campaign costs (all
-- from registry.sqlite3 today).
-- Conventions as in 020_accounts.sql. Each table names its one writer.

-- Writer: admin app. One row per recorded read, kept AVN_USAGE_DAYS, then folded into
-- usage_daily a whole UTC day at a time and removed.
CREATE TABLE IF NOT EXISTS usage_log
(
    id        UInt64,
    at        DateTime64(6, 'UTC'),
    surface   LowCardinality(String),
    actor     String,
    game_id   String,
    what      LowCardinality(String),
    shape     String,
    ms        UInt32,
    outcome   LowCardinality(String),
    source    LowCardinality(String),
    rows_read Nullable(UInt64)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(at)
ORDER BY (at, id);

-- Writer: admin app. A whole day's totals, written once from that day's log rows (so the p95
-- is exact and a repeated fold writes the same row again), and only then are that day's log
-- rows removed: a crash in between folds the same day again to the same totals. Log rows that
-- arrive for a day already folded (a clock step) are added to its row, p95 = the larger one,
-- as SQLite does today. Readers take usage_daily for folded days and usage_log for the rest.
CREATE TABLE IF NOT EXISTS usage_daily
(
    day         Date,
    game_id     String,
    surface     LowCardinality(String),
    what        LowCardinality(String),
    source      LowCardinality(String),
    outcome     LowCardinality(String),
    count       UInt64,
    total_ms    UInt64,
    p95_ms      UInt32,
    rows_read   Nullable(UInt64),
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (day, game_id, surface, what, source, outcome);

-- Writer: worker. The first sample of each UTC day per game (inserted only when FINAL shows
-- no row for that game and day): the game's share of the events table (from system.parts) and
-- how many events arrived. Replaces the SQLite file, WAL and free-page sizes, the summary lag
-- and the checkpoint time (db_health_checkpoint is not carried over).
CREATE TABLE IF NOT EXISTS db_health
(
    game_id                 UUID,
    date                    Date,
    measured_at             DateTime64(6, 'UTC'),
    bytes_on_disk           UInt64,
    data_compressed_bytes   UInt64,
    data_uncompressed_bytes UInt64,
    rows                    UInt64,
    active_parts            UInt32,
    events_received         Nullable(UInt64),
    events_per_day          Nullable(Float64),
    oldest_server_time      Nullable(DateTime64(6, 'UTC')),
    newest_server_time      Nullable(DateTime64(6, 'UTC')),
    row_version             UInt64,
    is_deleted              UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, date);

-- Writer: admin app. What an admin asked the worker to do. One row (id = 1). The admin app
-- inserts the default row (AVN_ANALYTICS_WORKER_DEFAULT_ENABLED) when FINAL shows none; until
-- then the worker reads a missing row as that default.
CREATE TABLE IF NOT EXISTS analytics_worker_control
(
    id          UInt8,
    desired     LowCardinality(String),
    revision    UInt64,
    changed_at  DateTime64(6, 'UTC'),
    changed_by  String,
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY id;

-- Writer: worker. Its heartbeat and current job. One row (id = 1).
CREATE TABLE IF NOT EXISTS analytics_worker_status
(
    id                    UInt8,
    worker                String,
    started_at            DateTime64(6, 'UTC'),
    heartbeat_at          DateTime64(6, 'UTC'),
    acknowledged_revision UInt64,
    observed              LowCardinality(String),
    game_id               Nullable(String),
    job                   Nullable(String),
    job_started_at        Nullable(DateTime64(6, 'UTC')),
    pending               String DEFAULT '{}',
    last_success_at       Nullable(DateTime64(6, 'UTC')),
    errors                String DEFAULT '{}',
    row_version           UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY id;

-- Writer: admin app (costs are fetched while a page is read). Rows a newer fetch no longer
-- returns get a tombstone in the same INSERT as the new rows. Order of one fetch:
-- campaign_costs, campaign_cost_versions, then campaign_cost_fetches.
CREATE TABLE IF NOT EXISTS campaign_costs
(
    app_id      String,
    day         Date,
    network     String,
    campaign    String,
    cost        Float64,
    installs    UInt64,
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (app_id, day, network, campaign);

-- Writer: admin app. Installs per app version (column version in SQLite, renamed so it can't
-- be mistaken for row_version). One fetch can return a key more than once: the writer adds
-- them up before inserting (SQLite did it with ON CONFLICT ... installs+excluded.installs).
CREATE TABLE IF NOT EXISTS campaign_cost_versions
(
    app_id      String,
    day         Date,
    network     String,
    campaign    String,
    app_version String,
    installs    UInt64,
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (app_id, day, network, campaign, app_version);

-- Writer: admin app. Written after the cost rows: it is what says they are fresh. A crash
-- before it leaves fresh rows marked as old, so the next page read fetches again.
CREATE TABLE IF NOT EXISTS campaign_cost_fetches
(
    app_id      String,
    first_day   Nullable(Date),
    last_day    Nullable(Date),
    fetched_at  DateTime64(6, 'UTC'),
    state       LowCardinality(String),
    detail      String DEFAULT '',
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY app_id;

-- Writer: admin app.
CREATE TABLE IF NOT EXISTS game_cost_settings
(
    game_id           UUID,
    app_id            String DEFAULT '',
    goals             String DEFAULT '{}',
    first_sdk_version String DEFAULT '',
    row_version       UInt64,
    is_deleted        UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY game_id;
