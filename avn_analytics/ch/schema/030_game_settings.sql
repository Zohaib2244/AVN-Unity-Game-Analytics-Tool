-- Each game's own settings and saved items (per-game .sqlite3 files today), including the
-- read-time interpretation tables: the dictionary (descriptions, canonical mappings, labels,
-- hidden), environment fixes, saved player groups and highlight rules.
-- Editing any of them never rewrites events: readers apply them at query time.
-- Writer of every table here: the admin app (RECORDS.md, open question 3 for the one write
-- the ingest app makes today: the standard level mappings).
-- Conventions as in 020_accounts.sql.

-- One row per event name. definition is the EventDefinition JSON (description, params,
-- labels, hidden, canonical mappings), exactly as today.
CREATE TABLE IF NOT EXISTS dictionary
(
    game_id     UUID,
    name        String,
    definition  String,
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, name);

-- Agent-written dictionary text nobody has confirmed yet. field: description or param:<key>.
CREATE TABLE IF NOT EXISTS dictionary_drafts
(
    game_id     UUID,
    name        String,
    field       String,
    batch_id    String,
    confidence  Nullable(String),
    source      Nullable(String),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, name, field);

-- One row per dictionary import, with every change it made, so it can be undone.
CREATE TABLE IF NOT EXISTS dictionary_imports
(
    game_id     UUID,
    id          UUID,
    created_at  DateTime64(6, 'UTC'),
    actor       String,
    options     String,
    summary     String,
    changes     String CODEC(ZSTD(3)),
    undone_at   Nullable(DateTime64(6, 'UTC')),
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, id);

-- "Count what this build sent as X as Y". id is the writer's microsecond stamp (an integer,
-- as the website's routes expect, below 2^53).
CREATE TABLE IF NOT EXISTS environment_fixes
(
    game_id          UUID,
    id               UInt64,
    from_environment String,
    to_environment   String,
    app_version      Nullable(String),
    build            Nullable(String),
    note             String DEFAULT '',
    created_at       DateTime64(6, 'UTC'),
    row_version      UInt64,
    is_deleted       UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, id);

-- Saved player groups, chip groups and checks. deleted_at is the soft delete the website can
-- undo (restore), so it stays a column. Names are unique per (game, kind) among live rows,
-- case-insensitively: checked by the writer.
CREATE TABLE IF NOT EXISTS player_group_library
(
    game_id     UUID,
    id          UUID,
    kind        LowCardinality(String),
    name        String,
    definition  String,
    updated_at  DateTime64(6, 'UTC'),
    deleted_at  Nullable(DateTime64(6, 'UTC')),
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, id);

-- Saved highlight rules. Names unique per game, case-insensitively: checked by the writer.
CREATE TABLE IF NOT EXISTS highlight_rules
(
    game_id     UUID,
    id          UUID,
    name        String,
    definition  String,
    updated_at  DateTime64(6, 'UTC'),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, id);

CREATE TABLE IF NOT EXISTS funnels
(
    game_id     UUID,
    id          UUID,
    name        String,
    definition  String,
    updated_at  DateTime64(6, 'UTC'),
    row_version UInt64,
    is_deleted  UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(row_version, is_deleted)
ORDER BY (game_id, id);

-- One-time setup steps done for a game (today only level_mappings).
CREATE TABLE IF NOT EXISTS standard_setup
(
    game_id     UUID,
    step        String,
    done_at     DateTime64(6, 'UTC'),
    row_version UInt64
)
ENGINE = ReplacingMergeTree(row_version)
ORDER BY (game_id, step)
