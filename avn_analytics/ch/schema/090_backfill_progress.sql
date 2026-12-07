-- Advance only after the event block has been acknowledged by ClickHouse.
CREATE TABLE IF NOT EXISTS backfill_progress
(
    game_id         UUID,
    last_rowid      Int64,
    last_event_id   String,
    checkpointed_at DateTime64(6, 'UTC') DEFAULT now64(6)
)
ENGINE = ReplacingMergeTree(checkpointed_at)
ORDER BY game_id;
