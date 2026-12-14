-- What a team and its agents line up for the next build, and whether an agent key may write.
-- Conventions as in 020_accounts.sql.

-- Writer: admin app (the website and MCP keys that may write). One row per item.
CREATE TABLE IF NOT EXISTS next_build
(
    game_id     UUID,
    id          UUID,
    title       String,
    why         String DEFAULT '',
    status      LowCardinality(String),
    version     String DEFAULT '',
    actor       String,
    created_at  DateTime64(6, 'UTC'),
    updated_at  DateTime64(6, 'UTC'),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, id);

-- A key reads only, unless the admin lets it save findings, next-build items and config drafts.
ALTER TABLE mcp_keys ADD COLUMN IF NOT EXISTS can_write Bool DEFAULT false;
