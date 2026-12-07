-- NutBot chats, messages, saved reports and agent instances, and the MCP keys (all from
-- registry.sqlite3 today).
-- Writer of every table here: the admin app (NutBot and the MCP server run inside it).
-- Conventions as in 020_accounts.sql.

-- updated_at moves with every message, so a chat gets a new row version per message (written
-- after the message row: a crash in between leaves the message with an older updated_at).
-- deleted_at is the soft delete the website can undo for a day. is_deleted is the prune: the
-- chat's tombstone first, then its messages are removed, so a crash leaves only orphaned
-- messages that nobody can open and the next prune removes.
CREATE TABLE IF NOT EXISTS nutbot_chats
(
    email         String,
    game_id       UUID,
    id            UUID,
    title         String DEFAULT '',
    harness       LowCardinality(String),
    model         String DEFAULT '',
    agent_session String DEFAULT '',
    created_at    DateTime64(6, 'UTC'),
    updated_at    DateTime64(6, 'UTC'),
    deleted_at    Nullable(DateTime64(6, 'UTC')),
    row_version   UInt64,
    is_deleted    UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (email, game_id, id);

-- Append-only. id is the writer's monotonic microsecond stamp: unique, in message order and
-- below 2^53 (the website reads it as a number). A pruned chat's messages are removed with
-- a lightweight DELETE.
CREATE TABLE IF NOT EXISTS nutbot_messages
(
    chat_id            UUID,
    id                 UInt64,
    role               LowCardinality(String),
    text               String DEFAULT '' CODEC(ZSTD(3)),
    tools              String DEFAULT '[]' CODEC(ZSTD(3)),
    actions            String DEFAULT '[]' CODEC(ZSTD(3)),
    scope              String DEFAULT '',
    error              String DEFAULT '',
    seconds            Nullable(Float64),
    harness            LowCardinality(String) DEFAULT '',
    model              String DEFAULT '',
    input_tokens       Nullable(UInt64),
    output_tokens      Nullable(UInt64),
    cache_read_tokens  Nullable(UInt64),
    cache_write_tokens Nullable(UInt64),
    cost_usd           Nullable(Float64),
    context_used       Nullable(UInt64),
    context_size       Nullable(UInt64),
    created_at         DateTime64(6, 'UTC')
)
ENGINE = MergeTree
ORDER BY (chat_id, id);

CREATE TABLE IF NOT EXISTS nutbot_reports
(
    game_id     UUID,
    id          UUID,
    email       String,
    title       String,
    body        String CODEC(ZSTD(3)),
    headline    String DEFAULT '',
    pinned      Bool DEFAULT false,
    chat_id     String DEFAULT '',
    created_at  DateTime64(6, 'UTC'),
    updated_at  DateTime64(6, 'UTC'),
    deleted_at  Nullable(DateTime64(6, 'UTC')),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, id);

-- One key per person or app, scoped to workspaces and games. The secret is kept as today
-- (keys can be shown again). Use counts live in mcp_key_use so a call never rewrites the key.
CREATE TABLE IF NOT EXISTS mcp_keys
(
    id            UUID,
    name          String,
    secret        String,
    workspace_ids Array(String),
    game_ids      Array(String),
    url_access    Bool DEFAULT false,
    enabled       Bool DEFAULT true,
    created_by    String,
    created_at    DateTime64(6, 'UTC'),
    row_version   UInt64,
    is_deleted    UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY id;

-- One row per call (or per flushed batch of calls). Readers: sum(calls), max(last_used_at)
-- GROUP BY key_id.
CREATE TABLE IF NOT EXISTS mcp_key_use
(
    key_id       UUID,
    day          Date,
    calls        SimpleAggregateFunction(sum, UInt64),
    last_used_at SimpleAggregateFunction(max, DateTime64(6, 'UTC'))
)
ENGINE = AggregatingMergeTree
ORDER BY (key_id, day);

-- Extra NutBot agent instances (feat/experiments branch). API keys stay in their 0600 files,
-- never here. Deleting an agent removes the defaults that name it first, then the agent;
-- readers treat a default naming an unknown agent as unset.
CREATE TABLE IF NOT EXISTS nutbot_agents
(
    id          String,
    driver      LowCardinality(String),
    label       String,
    home        String DEFAULT '',
    bin         String DEFAULT '',
    model       String DEFAULT '',
    base_url    String DEFAULT '',
    enabled     Bool DEFAULT true,
    created_by  String,
    created_at  DateTime64(6, 'UTC'),
    updated_at  DateTime64(6, 'UTC'),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY id;

-- Which agent chats and the test planner use by default (feat/experiments branch).
CREATE TABLE IF NOT EXISTS nutbot_agent_defaults
(
    key         String,
    value       String,
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY key;
