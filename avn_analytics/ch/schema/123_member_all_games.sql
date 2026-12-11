-- A member set to "all games in this workspace" opens every game of it, those added later too.
-- False for every existing member: their hand-picked lists (game_access) stay as they are.
ALTER TABLE workspace_members ADD COLUMN IF NOT EXISTS all_games Bool DEFAULT false;
