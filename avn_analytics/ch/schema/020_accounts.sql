-- Games, ingest keys, workspaces, people, game access, the audit log and each workspace's
-- events standard (all from registry.sqlite3 today).
-- Writer of every table here: the admin app (one process, one lock per key).
-- Conventions (docs/clickhouse/RECORDS.md, "Conventions"):
--   row_version  the writer's monotonic clock in microseconds, a new value on every write
--   is_deleted   1 = a hard delete (a tombstone row), only on tables that delete rows
--   no PARTITION BY on record tables, so one INSERT is one part and lands all or nothing
--   readers use FINAL
--   every write is a synchronous INSERT (never async_insert), so the next read sees it
--   unique names and other check-then-write rules are checked by the one writer while it holds
--   its in-process lock for that key (the admin app runs one process: uvicorn --workers 1)

-- (bundle_id, platform) is unique among live games, and a workspace holds one game per
-- (lower(name), platform): both checked by the writer (Storage.register_game / update_game,
-- Accounts.move_game). Read by the ingest app on every request (key check, archived games).
CREATE TABLE IF NOT EXISTS games
(
    id                  UUID,
    name                String,
    bundle_id           String,
    platform            LowCardinality(String),
    notes               String DEFAULT '',
    created_at          DateTime64(6, 'UTC'),
    archived_at         Nullable(DateTime64(6, 'UTC')),
    workspace_id        Nullable(UUID),
    icon_updated_at     Nullable(DateTime64(6, 'UTC')),
    retention_min_users Nullable(UInt32),
    levels_min_players  Nullable(UInt32),
    funnels_min_players Nullable(UInt32),
    row_version         UInt64,
    is_deleted          UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY id;

-- The full key (api_key) is kept for keys made since keys became copyable, as today.
-- The per-minute request counter (window, requests) is not kept here (RECORDS.md, open
-- question 2).
CREATE TABLE IF NOT EXISTS api_keys
(
    game_id     UUID,
    id          UUID,
    key_hash    String,
    prefix      String,
    label       String,
    created_at  DateTime64(6, 'UTC'),
    revoked_at  Nullable(DateTime64(6, 'UTC')),
    api_key     Nullable(String),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, id);

-- Names are unique case-insensitively: checked by the writer.
CREATE TABLE IF NOT EXISTS workspaces
(
    id                  UUID,
    name                String,
    created_at          DateTime64(6, 'UTC'),
    retention_min_users UInt32 DEFAULT 100,
    levels_min_players  UInt32 DEFAULT 30,
    funnels_min_players UInt32 DEFAULT 30,
    row_version         UInt64,
    is_deleted          UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY id;

CREATE TABLE IF NOT EXISTS workspace_nutbot
(
    workspace_id UUID,
    access       LowCardinality(String),
    row_version  UInt64,
    is_deleted   UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY workspace_id;

CREATE TABLE IF NOT EXISTS workspace_members
(
    workspace_id UUID,
    email        String,
    role         LowCardinality(String),
    row_version  UInt64,
    is_deleted   UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (workspace_id, email);

CREATE TABLE IF NOT EXISTS team_users
(
    email        String,
    name         String DEFAULT '',
    role         LowCardinality(String),
    added_by     String,
    created_at   DateTime64(6, 'UTC'),
    last_seen_at Nullable(DateTime64(6, 'UTC')),
    row_version  UInt64,
    is_deleted   UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY email;

CREATE TABLE IF NOT EXISTS game_access
(
    email       String,
    game_id     UUID,
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (email, game_id);

-- Append-only. id is the writer's monotonic microsecond stamp (unique, below 2^53).
CREATE TABLE IF NOT EXISTS audit_log
(
    id      UInt64,
    at      DateTime64(6, 'UTC'),
    actor   String,
    action  LowCardinality(String),
    game_id Nullable(String),
    detail  String DEFAULT ''
)
ENGINE = MergeTree
ORDER BY (at, id);

CREATE TABLE IF NOT EXISTS workspace_standard
(
    workspace_id UUID,
    text         String CODEC(ZSTD(3)),
    uploaded_at  DateTime64(6, 'UTC'),
    uploaded_by  String,
    row_version  UInt64,
    is_deleted   UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY workspace_id;
