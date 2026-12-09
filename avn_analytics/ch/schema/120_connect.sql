-- Connect to AVN Analytics: the editor plugin finds or creates a game by bundle ID and gets its
-- ingest keys (docs/connect.md). New games wait for the owner's approval, but their keys work
-- at once, so a game made this way has an approval state.
-- Writers (RECORDS.md, 4.8): the ingest app creates requests, games and keys and answers the
-- signed Approve/Deny links from the push notification; the admin app decides, edits and
-- manages the token. game_sdk is written by ingest only.
-- Conventions as in 020_accounts.sql.

-- approved | pending | denied. Pending and denied games are not listed anywhere (the website,
-- MCP, NutBot); their events are kept. Denied games' keys are refused.
ALTER TABLE games ADD COLUMN IF NOT EXISTS approval LowCardinality(String) DEFAULT 'approved';

-- One row per connect call that made at least one new game. The games' own rows hold the live
-- name, bundle IDs and workspace (an edit changes them there); this row keeps who asked, from
-- where, and what was decided. revoked_keys: the key IDs a deny switched off (JSON list), so an
-- approval after a deny can switch them on again.
CREATE TABLE IF NOT EXISTS connect_requests
(
    id              UUID,
    created_at      DateTime64(6, 'UTC'),
    status          LowCardinality(String),
    requester_name  String DEFAULT '',
    requester_email String DEFAULT '',
    machine         String DEFAULT '',
    requested_from  String DEFAULT '',
    product_name    String DEFAULT '',
    company_name    String DEFAULT '',
    android_game_id Nullable(UUID),
    ios_game_id     Nullable(UUID),
    app_version     String DEFAULT '',
    unity_version   String DEFAULT '',
    plugin_version  String DEFAULT '',
    sdk_version     String DEFAULT '',
    decided_at      Nullable(DateTime64(6, 'UTC')),
    decided_by      String DEFAULT '',
    decided_via     LowCardinality(String) DEFAULT '',
    revoked_keys    String DEFAULT '[]',
    row_version     UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY id;

-- The one global provisioning token, kept as a hash. A new token revokes the one before it;
-- old rows stay as history. Writer: the admin app.
CREATE TABLE IF NOT EXISTS connect_tokens
(
    id          UUID,
    token_hash  String,
    prefix      String,
    created_at  DateTime64(6, 'UTC'),
    created_by  String,
    revoked_at  Nullable(DateTime64(6, 'UTC')),
    revoked_by  String DEFAULT '',
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY id;

-- Small named values of this feature (today only the key that signs the Approve/Deny links),
-- made on first use.
CREATE TABLE IF NOT EXISTS connect_state
(
    name        String,
    value       String,
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY name;

-- The SDK and editor plugin versions a game last reported in a batch's context. At most one
-- write per game per minute, by the ingest app only.
CREATE TABLE IF NOT EXISTS game_sdk
(
    game_id        UUID,
    sdk_version    String DEFAULT '',
    plugin_version String DEFAULT '',
    seen_at        DateTime64(6, 'UTC'),
    row_version    UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY game_id;
