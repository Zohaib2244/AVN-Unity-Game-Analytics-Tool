-- What a key may do beyond reading and saving drafts (can_write): run the A/B test pipeline
-- (start, stop, queue, ship winners ...) and edit Remote Config (variables, overrides, publish).
-- Keys made before this column keep both off.
ALTER TABLE mcp_keys ADD COLUMN IF NOT EXISTS can_run_tests Bool DEFAULT false;
ALTER TABLE mcp_keys ADD COLUMN IF NOT EXISTS can_edit_config Bool DEFAULT false;
