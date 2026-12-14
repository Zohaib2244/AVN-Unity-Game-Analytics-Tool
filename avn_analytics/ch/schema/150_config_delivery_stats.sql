-- Writer: each ingest process. Bounded, best-effort counters from POST /v1/config.
-- Player IDs are SHA-256 hashes; variable rows track one key and its value provenance per
-- successful fetch. Request rows track all outcomes, including refused and failed attempts.
-- Rows from multiple processes append independently; readers sum requests and count unique
-- hashed players with uniqExact. Retain 90 days.
CREATE TABLE IF NOT EXISTS config_delivery_stats
(
    game_id       UUID,
    hour          DateTime('UTC'),
    config_version UInt32,
    app_version   LowCardinality(String),
    platform      LowCardinality(String),
    kind          LowCardinality(String),
    outcome       LowCardinality(String),
    variable_key  String,
    value_source  String,
    requests      UInt64,
    player_hash   String
)
ENGINE = MergeTree
PARTITION BY toYYYYMMDD(hour)
ORDER BY (game_id, hour, kind, outcome, config_version, app_version, platform,
          variable_key, value_source, player_hash)
TTL hour + INTERVAL 90 DAY DELETE;
