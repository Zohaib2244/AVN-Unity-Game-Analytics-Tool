-- Keep the standalone ingest phase runnable before the records migrations are integrated.
-- The records migration creates the same table with IF NOT EXISTS.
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
