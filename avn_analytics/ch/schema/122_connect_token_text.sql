-- The provisioning token's text, so a global admin can copy it again (as api_keys.api_key does
-- for game keys). Null for a token made before this column, and for every revoked token.
-- Never returned by a list or status read, only by the admin route that reveals it.
ALTER TABLE connect_tokens ADD COLUMN IF NOT EXISTS token Nullable(String);
