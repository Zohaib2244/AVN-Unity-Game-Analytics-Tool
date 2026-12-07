-- The SQLite-to-ClickHouse event copy is gone (0.2.0): drop its progress table. A database made
-- by 0.2.0 or later never had it (090 was removed with the copy).
DROP TABLE IF EXISTS backfill_progress;
