-- A game's history: the releases its editor plugin reports and the notes people add by hand.
-- Published config versions (rc_versions) and the builds seen in events complete the timeline.
-- Conventions as in 020_accounts.sql.

-- Writer: ingest app (POST /v1/releases). One row per app version and build of a game; sending
-- the same one again replaces it.
CREATE TABLE IF NOT EXISTS releases
(
    game_id        UUID,
    app_version    String,
    build          String,
    release_id     UUID,
    notes          String DEFAULT '',
    changes        String DEFAULT '[]',
    commit_hash    Nullable(String),
    branch         Nullable(String),
    built_at       DateTime64(6, 'UTC'),
    sdk_version    Nullable(String),
    plugin_version Nullable(String),
    received_at    DateTime64(6, 'UTC'),
    updated_at     DateTime64(6, 'UTC'),
    row_version    UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, app_version, build);

-- Writer: admin app. Things that happened outside the builds and config (ad spend, a store
-- feature, an ad network change, an outage).
CREATE TABLE IF NOT EXISTS history_notes
(
    game_id     UUID,
    id          UUID,
    at          DateTime64(6, 'UTC'),
    kind        LowCardinality(String),
    title       String,
    details     String DEFAULT '',
    actor       String,
    created_at  DateTime64(6, 'UTC'),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, id);
