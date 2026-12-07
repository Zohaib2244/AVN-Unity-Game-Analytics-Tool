CREATE TABLE IF NOT EXISTS schema_migrations
(
    version UInt16,
    name String,
    applied_at DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree
ORDER BY version
