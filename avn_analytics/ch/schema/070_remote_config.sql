-- Remote Config: per-game features, draft variables and overrides, build manifests, published
-- versions, settings, its audit log, variable requests and audiences.
-- These tables come from the feat/experiments branch (not yet on main).
-- Writers: the admin app for everything a person, NutBot or the planner changes. The ingest app
-- writes only rc_builds. The experiments pass writes audience_members and audience_state
-- (RECORDS.md, open question 1, decides whether that pass runs in the worker or the admin app).
-- Conventions as in 020_accounts.sql.

-- Writer: admin app. Turning Remote Config on or off writes this row, then the game's
-- rc_audit row.
CREATE TABLE IF NOT EXISTS game_features
(
    game_id     UUID,
    feature     LowCardinality(String),
    enabled     Bool,
    changed_by  String,
    changed_at  DateTime64(6, 'UTC'),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, feature);

-- Writer: admin app. Values, bounds and allowed lists as JSON text, as today.
CREATE TABLE IF NOT EXISTS rc_variables
(
    game_id       UUID,
    key           String,
    type          LowCardinality(String),
    default_value String,
    min           Nullable(Float64),
    max           Nullable(Float64),
    allowed       Nullable(String),
    live          Bool DEFAULT false,
    description   String DEFAULT '',
    source        LowCardinality(String) DEFAULT 'person',
    created_at    DateTime64(6, 'UTC'),
    updated_at    DateTime64(6, 'UTC'),
    archived_at   Nullable(DateTime64(6, 'UTC')),
    row_version   UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, key);

-- Writer: admin app. Reordering, and shipping a test's values to an audience (which puts the
-- new override first), write every override again in one INSERT.
CREATE TABLE IF NOT EXISTS rc_overrides
(
    game_id     UUID,
    id          UUID,
    position    Int32,
    key         String,
    value       String,
    targeting   String,
    note        String DEFAULT '',
    enabled     Bool DEFAULT true,
    created_at  DateTime64(6, 'UTC'),
    updated_at  DateTime64(6, 'UTC'),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, id);

-- Writer: ingest app (POST /v1/config). The first time a build's manifest is seen. Every
-- column is duplicate-safe, so two racing requests for a new build need no lock.
CREATE TABLE IF NOT EXISTS rc_builds
(
    game_id       UUID,
    manifest_hash String,
    platform      SimpleAggregateFunction(any, Nullable(String)),
    app_version   SimpleAggregateFunction(any, Nullable(String)),
    build         SimpleAggregateFunction(any, Nullable(String)),
    keys          SimpleAggregateFunction(any, String),
    first_seen    SimpleAggregateFunction(min, DateTime64(6, 'UTC'))
)
ENGINE = AggregatingMergeTree
ORDER BY (game_id, manifest_hash);

-- Writer: admin app. Published snapshots, append-only, never edited. A version number is
-- max(version) + 1, taken by the one writer under its per-game lock: two writers would take
-- the same number, which is why this table must never get a second writer (open question 1).
-- Writing the version row is what publishes, so it is always the last write of a publish,
-- rollback, ship or refresh (its audit row and the rows it was compiled from come before it).
CREATE TABLE IF NOT EXISTS rc_versions
(
    game_id      UUID,
    version      UInt32,
    snapshot     String CODEC(ZSTD(3)),
    published_at DateTime64(6, 'UTC'),
    actor        String,
    note         String DEFAULT ''
)
ENGINE = MergeTree
ORDER BY (game_id, version);

-- Writer: admin app.
CREATE TABLE IF NOT EXISTS rc_settings
(
    game_id     UUID,
    key         String,
    value       String,
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, key);

-- Append-only. id is the writer's monotonic microsecond stamp.
CREATE TABLE IF NOT EXISTS rc_audit
(
    game_id UUID,
    id      UInt64,
    at      DateTime64(6, 'UTC'),
    actor   String,
    via     LowCardinality(String),
    action  LowCardinality(String),
    target  String DEFAULT '',
    before  Nullable(String),
    after   Nullable(String),
    reason  String DEFAULT ''
)
ENGINE = MergeTree
ORDER BY (game_id, at, id);

-- Writer: admin app (open question 1: the experiments pass marks accepted requests live).
-- One open request per key, and none for a key that is already a variable: checked by the
-- writer. Accepting writes the request row first, then the variable (as today).
CREATE TABLE IF NOT EXISTS rc_requests
(
    game_id      UUID,
    id           UUID,
    key          String,
    spec         String,
    where_used   String DEFAULT '',
    why          String DEFAULT '',
    requested_by String,
    via          LowCardinality(String),
    status       LowCardinality(String),
    created_at   DateTime64(6, 'UTC'),
    decided_by   Nullable(String),
    decided_at   Nullable(DateTime64(6, 'UTC')),
    note         String DEFAULT '',
    row_version  UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, id);

-- Writer: admin app. deleted_at is a soft delete. Live names are unique per game,
-- case-insensitively: checked by the writer.
CREATE TABLE IF NOT EXISTS audiences
(
    game_id     UUID,
    id          UUID,
    name        String,
    description String DEFAULT '',
    rules       String,
    protected   Bool DEFAULT false,
    created_by  String,
    via         LowCardinality(String) DEFAULT 'person',
    created_at  DateTime64(6, 'UTC'),
    updated_at  DateTime64(6, 'UTC'),
    deleted_at  Nullable(DateTime64(6, 'UTC')),
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, id);

-- Writer: the experiments pass. Each refresh writes a whole new member set under a new
-- generation, then audience_state names that generation (the switch), then older generations
-- are removed with a lightweight DELETE. Readers take only the generation audience_state
-- names. audience_id is text because the protected players' set is called __protected.
-- Keyed by player first: the config endpoint asks "which audiences is this player in".
CREATE TABLE IF NOT EXISTS audience_members
(
    game_id     UUID,
    player      String,
    audience_id String,
    generation  UInt64
)
ENGINE = MergeTree
ORDER BY (game_id, player, audience_id, generation);

-- Writer: the experiments pass. rules_version is the audiences row_version the set was worked
-- out from, so a state older than the audience's last edit reads as stale (today the admin
-- deletes the state row on edit).
CREATE TABLE IF NOT EXISTS audience_state
(
    game_id       UUID,
    audience_id   String,
    generation    UInt64,
    rules_version UInt64,
    computed_at   DateTime64(6, 'UTC'),
    size          UInt64,
    note          String DEFAULT '',
    row_version   UInt64,
    is_deleted    UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, audience_id);
