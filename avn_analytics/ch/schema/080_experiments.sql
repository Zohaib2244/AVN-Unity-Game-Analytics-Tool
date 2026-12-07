-- A/B tests, enrolments, results, alerts and the AI test planner's records.
-- These tables come from the feat/experiments branch (not yet on main).
-- Writers: the admin app for the tests, goals, proposals, learnings, profiles and planner
-- tasks. The experiments pass for enrolments, its cursor, results and alerts (RECORDS.md, open
-- question 1, decides whether that pass runs in the worker or the admin app).
-- Conventions as in 020_accounts.sql.

-- Writer: admin app (plus the experiments pass for safety stops, time limits and self-adjusting
-- weights: open question 1). id looks like e1a2b3c4d5. is_deleted removes a draft.
-- Starting, pausing, ending or deciding writes this row, then the rc_audit row, then the new
-- rc_versions snapshot (which is what players get, so it goes last). Open question 5 covers a
-- crash between this row and the snapshot.
CREATE TABLE IF NOT EXISTS experiments
(
    game_id     UUID,
    id          String,
    name        String,
    hypothesis  String DEFAULT '',
    status      LowCardinality(String),
    definition  String,
    salt        String,
    layer_lo    Nullable(Int32),
    layer_hi    Nullable(Int32),
    ramp_until  Nullable(DateTime64(6, 'UTC')),
    created_by  String,
    via         LowCardinality(String) DEFAULT 'person',
    created_at  DateTime64(6, 'UTC'),
    updated_at  DateTime64(6, 'UTC'),
    started_at  Nullable(DateTime64(6, 'UTC')),
    started_by  Nullable(String),
    ended_at    Nullable(DateTime64(6, 'UTC')),
    ended_by    Nullable(String),
    end_reason  Nullable(String),
    decision    Nullable(String),
    weights     Nullable(String),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, id);

-- Writer: admin app. A layer's salt is made once, the first time a test starts in it, and
-- never changed: the writer only inserts when FINAL shows no row.
CREATE TABLE IF NOT EXISTS experiment_layers
(
    game_id     UUID,
    layer       String,
    salt        String,
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, layer);

-- Writer: the experiments pass, from REMOTE_CONFIG_ANALYSIS Applied / Exposed events. Every
-- column is duplicate-safe (min / any), so reading a window of events twice changes nothing
-- and the cursor can be written after the rows. Readers GROUP BY the key (or use FINAL).
-- A player keeps the first variant recorded for a test (as SQLite's ON CONFLICT does): before
-- inserting, the writer looks up the batch's players that are already enrolled and writes
-- their recorded variant again, so any() only ever sees one value per key.
-- Keyed by player first: the config endpoint asks for one player's enrolments.
CREATE TABLE IF NOT EXISTS experiment_enrolments
(
    game_id       UUID,
    player        String,
    experiment_id String,
    variant       SimpleAggregateFunction(any, String),
    applied_at    SimpleAggregateFunction(min, DateTime64(6, 'UTC')),
    exposed_at    SimpleAggregateFunction(min, Nullable(DateTime64(6, 'UTC')))
)
ENGINE = AggregatingMergeTree
ORDER BY (game_id, player, experiment_id);

-- Writer: the experiments pass. How far enrolments have read, by server time (the facts id
-- it used today goes away with the facts). Written after the enrolment rows it covers. An
-- insert becomes visible a little after its server time (async insert flush), so the pass
-- reads only up to now minus a safety lag and starts each window a lag before the cursor;
-- the overlap is read twice, which the enrolment columns make harmless.
-- A test's start inserts the cursor only when FINAL shows none (INSERT OR IGNORE today).
CREATE TABLE IF NOT EXISTS experiment_cursor
(
    game_id             UUID,
    name                String,
    through_server_time DateTime64(6, 'UTC'),
    row_version         UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, name);

-- Writer: the experiments pass, and the admin app when a person asks for fresh results. Both
-- write a whole result computed at computed_at, so the newest one winning is correct.
CREATE TABLE IF NOT EXISTS experiment_results
(
    game_id       UUID,
    experiment_id String,
    computed_at   DateTime64(6, 'UTC'),
    result        String CODEC(ZSTD(3)),
    row_version   UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, experiment_id);

-- Writer: the experiments pass. Append-only. id is the writer's monotonic microsecond stamp.
-- Seen/unseen is not a column here (another process marks alerts seen): see
-- experiment_alerts_seen.
CREATE TABLE IF NOT EXISTS experiment_alerts
(
    game_id       UUID,
    id            UInt64,
    experiment_id Nullable(String),
    at            DateTime64(6, 'UTC'),
    kind          LowCardinality(String),
    message       String
)
ENGINE = MergeTree
ORDER BY (game_id, at, id);

-- Writer: admin app. Alerts with an id above seen_through_id are unseen. "Mark all seen" sets
-- it to the newest alert's id.
CREATE TABLE IF NOT EXISTS experiment_alerts_seen
(
    game_id         UUID,
    seen_through_id UInt64,
    row_version     UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY game_id;

-- Writer: admin app (the weekly review in the experiments pass stamps reviewed_at: open
-- question 1; a second writer here could put back a goal's old definition). deleted_at is a
-- soft delete.
CREATE TABLE IF NOT EXISTS experiment_goals
(
    game_id     UUID,
    id          UUID,
    definition  String,
    created_by  String,
    created_at  DateTime64(6, 'UTC'),
    updated_at  DateTime64(6, 'UTC'),
    reviewed_at Nullable(DateTime64(6, 'UTC')),
    deleted_at  Nullable(DateTime64(6, 'UTC')),
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, id);

-- Writer: admin app.
CREATE TABLE IF NOT EXISTS experiment_proposals
(
    game_id     UUID,
    id          UUID,
    kind        LowCardinality(String),
    title       String,
    payload     String,
    reasoning   String DEFAULT '',
    evidence    String DEFAULT '[]',
    status      LowCardinality(String),
    created_by  String,
    via         LowCardinality(String),
    created_at  DateTime64(6, 'UTC'),
    decided_by  Nullable(String),
    decided_at  Nullable(DateTime64(6, 'UTC')),
    note        String DEFAULT '',
    result      Nullable(String),
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, id);

-- Writer: admin app. Across games (registry today). deleted_at is a soft delete.
CREATE TABLE IF NOT EXISTS experiment_learnings
(
    id            UUID,
    game_id       UUID,
    profile       String,
    variable      Nullable(String),
    change        String DEFAULT '',
    audience      String DEFAULT '',
    effects       String DEFAULT '{}',
    evidence      String,
    status        LowCardinality(String),
    summary       String,
    notes         String DEFAULT '',
    experiment_id Nullable(String),
    players       Nullable(UInt64),
    created_by    String,
    via           LowCardinality(String),
    created_at    DateTime64(6, 'UTC'),
    deleted_at    Nullable(DateTime64(6, 'UTC')),
    row_version   UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY id;

-- Writer: admin app.
CREATE TABLE IF NOT EXISTS game_profiles
(
    game_id     UUID,
    profile     String,
    updated_by  String,
    updated_at  DateTime64(6, 'UTC'),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY game_id;

-- Writer: admin app (the planner loop claims and finishes tasks. The experiments pass adds
-- tasks when it runs elsewhere: open question 1).
CREATE TABLE IF NOT EXISTS experiment_agent_tasks
(
    game_id       UUID,
    id            UUID,
    trigger       LowCardinality(String),
    message       String,
    experiment_id Nullable(String),
    status        LowCardinality(String),
    created_at    DateTime64(6, 'UTC'),
    started_at    Nullable(DateTime64(6, 'UTC')),
    finished_at   Nullable(DateTime64(6, 'UTC')),
    chat_id       Nullable(String),
    error         Nullable(String),
    row_version   UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, id);
