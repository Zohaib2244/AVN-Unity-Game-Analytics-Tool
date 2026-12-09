-- Connect: a request is either a new game ('game', as before) or a plugin asking for a key for a
-- game an admin already made ('key'; docs/connect.md). A key request links the existing game in
-- android_game_id or ios_game_id; approving or denying it never changes that game. Rows that
-- existed before this column are all new-game requests.
ALTER TABLE connect_requests ADD COLUMN IF NOT EXISTS kind LowCardinality(String) DEFAULT 'game';
