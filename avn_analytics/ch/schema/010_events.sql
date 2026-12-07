-- Raw events of every game, one row per event, kept forever (no TTL).
-- See docs/clickhouse/PLAN.md section 2.1 and docs/clickhouse/RECORDS.md.
-- Writer: the ingest app (and the one-off backfill). Values are stored as sent and interpreted
-- at read time (dictionary, environment fixes, segments ...).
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
    -- Only for a client time that did not parse: the original text (client_time then holds
    -- the server time). Counted on Data health.
    client_ts_raw    Nullable(String),
    INDEX event_id_bf event_id TYPE bloom_filter GRANULARITY 4
)
ENGINE = ReplacingMergeTree
-- Partitioned by the month the server received the event, not the client month: a device
-- with a wrong clock can send any year, which would make one partition per odd month.
PARTITION BY (game_id, toYYYYMM(server_time))
ORDER BY (game_id, event_date, player, client_time, event_id)
