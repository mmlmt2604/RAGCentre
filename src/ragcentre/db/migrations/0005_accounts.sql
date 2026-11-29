-- Accounts, browser sessions, named API keys and team memberships.
-- `users.is_platform_admin` has no default: every insert says explicitly whether the user is an administrator.
-- Platform administrators hold no memberships; they reach every team through the capability map.
-- `api_keys.team_id` is NULL only for a key minted before keys were tied to a team; such a key is refused everywhere.
CREATE TABLE users (
  id TEXT PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
  is_platform_admin INTEGER NOT NULL CHECK (is_platform_admin IN (0, 1)),
  auth_version INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE local_credentials (
  user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  password_hash TEXT NOT NULL,
  password_changed_at TEXT NOT NULL
);

CREATE TABLE user_sessions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash TEXT NOT NULL UNIQUE,
  auth_version INTEGER NOT NULL,
  csrf_secret TEXT NOT NULL,
  created_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX user_sessions_user ON user_sessions (user_id);
CREATE INDEX user_sessions_expires ON user_sessions (expires_at);

CREATE TABLE api_keys (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  scope TEXT NOT NULL CHECK (scope IN ('read', 'full')),
  token_hash TEXT NOT NULL UNIQUE,
  team_id TEXT REFERENCES teams(id),
  created_by_user_id TEXT REFERENCES users(id),
  created_at TEXT NOT NULL,
  last_used_at TEXT
);
CREATE INDEX api_keys_team ON api_keys (team_id);

-- A user's role in a team. A user may hold one row per source (a local grant and an IdP grant); the effective
-- role is the highest across sources.
CREATE TABLE team_memberships (
  team_id TEXT NOT NULL REFERENCES teams(id),
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('viewer', 'editor', 'owner')),
  source TEXT NOT NULL CHECK (source IN ('local', 'idp')),
  created_at TEXT NOT NULL,
  PRIMARY KEY (team_id, user_id, source)
);
CREATE INDEX team_memberships_user ON team_memberships (user_id);
