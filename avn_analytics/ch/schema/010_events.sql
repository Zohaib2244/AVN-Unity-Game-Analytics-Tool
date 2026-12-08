-- Raw events of every game, one row per event, kept forever (no TTL).
-- See docs/clickhouse/PLAN.md section 2.1 and docs/clickhouse/RECORDS.md.
-- Writer: the ingest app inserts. The admin app only removes: an
-- app version's events (Game settings, Data) and a deleted game's rows (RECORDS.md).
-- Values are stored as sent and interpreted at read time (dictionary, environment fixes,
-- segments ...). Inserts are de-duplicated by event_id first (PLAN.md 2.2); exact reads use
-- FINAL. No materialized view may sum or count inserts into this table.
CREATE TABLE IF NOT EXISTS events
(
    game_id          UUID,
    -- The SDK's event ID (a UUID, stored as the text the server wrote). Unique per game.
    event_id         String,
    name             LowCardinality(String),
    client_time      DateTime64(6, 'UTC'),
    -- When the server received the batch (one value for every event of a batch).
    server_time      DateTime64(6, 'UTC'),
    event_date       Date MATERIALIZED toDate(client_time),
    user_id          Nullable(String),
    device_id        Nullable(String),
    -- Every event has user_id or device_id. The empty string only guards old rows.
    player           String MATERIALIZED coalesce(user_id, device_id, ''),
    session_id       String,
    app_version      LowCardinality(String),
    build            LowCardinality(String),
    platform         LowCardinality(String),
    -- As sent. Readers lower-case it and apply environment fixes and session environments.
    environment      LowCardinality(Nullable(String)),
    -- Set by the server from the request, never by the client.
    country          LowCardinality(Nullable(String)),
    -- How the SDK sent the batch (X-AVN-Delivery), when it said.
    delivery         LowCardinality(Nullable(String)),
    standard         LowCardinality(Nullable(String)),
    standard_version Nullable(UInt32),
    -- Parameter values as sent, as text (numbers as their JSON text). Types are in raw.
    params           Map(LowCardinality(String), String),
    -- The whole envelope as stored, JSON. Raw-event views and exports read it.
    raw              String CODEC(ZSTD(3)),
    -- Only for a client time DateTime64 cannot hold (before 1900 or after 2299) or an old
    -- row whose text did not parse: the original text (client_time then holds the server
    -- time, so such an event's retry is not removed by merges, only by the ingest ID check).
    -- Counted on Data health.
    client_ts_raw    Nullable(String),
    INDEX event_id_bf event_id TYPE bloom_filter GRANULARITY 4
)
ENGINE = ReplacingMergeTree
-- ReplacingMergeTree only removes a duplicate that lands in the same partition with the same
-- sorting key, so both are made only of what the SDK sent (a retry repeats them exactly). The
-- server time is not: a retry that crosses a month boundary would land in another partition
-- and never be removed. A device with a wrong clock can send any year, so the month is clamped
-- to 2020-01 .. 2039-12 to keep the number of partitions bounded (the client time itself is
-- kept as sent).
-- Sharing months across games lets each async flush create just one part per month touched.
PARTITION BY toYYYYMM(least(greatest(event_date, toDate('2020-01-01')), toDate('2039-12-01')))
-- Keep the default old_parts_lifetime so merge inputs remain available for crash recovery.
ORDER BY (game_id, event_date, player, client_time, event_id);
