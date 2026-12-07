-- Keep the last folded log ID per group so an interrupted fold can resume without counting
-- rows twice. An old day may receive new rows after the first fold.
ALTER TABLE usage_daily ADD COLUMN IF NOT EXISTS folded_through UInt64 DEFAULT 0;

-- A default workspace inserted during the legacy bootstrap may be visible before its members
-- have been copied. Remember that one-time step across an interrupted admin startup.
ALTER TABLE workspaces ADD COLUMN IF NOT EXISTS bootstrap_pending Bool DEFAULT false;
