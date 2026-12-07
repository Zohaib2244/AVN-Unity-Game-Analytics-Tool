-- Records the ingest app keeps beside the events.
-- Writer of both tables: the ingest app.

-- Per game, UTC day, app and delivery: events stored, events already known, batches refused.
-- Readers always sum() with GROUP BY (merges are background work and may not have run).
-- Plain counters: a retried batch that failed after its events were stored counts them again
-- as duplicates, as with any counter (RECORDS.md, ingest transaction).
CREATE TABLE IF NOT EXISTS ingest_tally
(
    game_id     UUID,
    day         Date,
    platform    LowCardinality(String),
    app_version LowCardinality(String),
    delivery    LowCardinality(String),
    accepted    UInt64,
    duplicates  UInt64,
    rejected    UInt64
)
ENGINE = SummingMergeTree((accepted, duplicates, rejected))
ORDER BY (game_id, day, platform, app_version, delivery);

-- The environment each session declared (the batch's environment, or session_start's
-- environment parameter), lower-cased and cut to 64 characters, so every event of a session
-- can be filtered by it. The latest declaration wins: row_version is the receiving batch's
-- server time in microseconds, and the ingest app writes one row per session per batch.
CREATE TABLE IF NOT EXISTS session_environments
(
    game_id     UUID,
    session_id  String,
    environment LowCardinality(String),
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, session_id)
