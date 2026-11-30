-- Accounts, browser sessions, named API keys, team memberships and the audit log.
-- `users.is_platform_admin` has no default: every insert says explicitly whether the user is an administrator.
-- Platform administrators hold no memberships; they reach every team through the capability map.
-- Every API key belongs to one team, was made by one user and expires. What a key may do is the narrower of its scope
-- and its creator's current role in the team, read on each request; revoking a key deletes its row.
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

-- A person who signs in through the organisation's identity provider is known by the pair (issuer, subject),
-- never by email or username: those can be changed or reused at the provider. The first sign-in creates the user
-- and this row together; later ones find the user here.
CREATE TABLE user_identities (
  issuer TEXT NOT NULL,
  subject TEXT NOT NULL,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  PRIMARY KEY (issuer, subject)
);
CREATE INDEX user_identities_user ON user_identities (user_id);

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

-- One-time links that let a person choose their password: how a new user gets in, and how an administrator
-- resets one. Only the SHA-256 of the token is stored; the token itself is shown once, when it is issued. A link
-- may carry a team and role to grant when it is redeemed. Issuing a new link removes the user's unused ones.
CREATE TABLE user_setup_links (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash TEXT NOT NULL UNIQUE,
  team_id TEXT REFERENCES teams(id),
  role TEXT CHECK (role IN ('viewer', 'editor', 'owner')),
  expires_at TEXT NOT NULL,
  used_at TEXT,
  created_by TEXT REFERENCES users(id) ON DELETE SET NULL,  -- NULL: issued by the operator on the command line
  created_at TEXT NOT NULL,
  CHECK ((team_id IS NULL) = (role IS NULL))
);
CREATE INDEX user_setup_links_user ON user_setup_links (user_id);

CREATE TABLE api_keys (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  scope TEXT NOT NULL CHECK (scope IN ('read', 'full')),
  token_hash TEXT NOT NULL UNIQUE,
  team_id TEXT NOT NULL REFERENCES teams(id),
  created_by_user_id TEXT NOT NULL REFERENCES users(id),
  expires_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  last_used_at TEXT
);
CREATE INDEX api_keys_team ON api_keys (team_id);
CREATE INDEX api_keys_creator ON api_keys (created_by_user_id);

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

-- Who did what. Rows hold ids and fixed codes only: no credential, query text or content (ragcentre.audit
-- builds every row and refuses anything else). `team_id` is NULL for an event that belongs to no team (a login,
-- a platform action, a denied call whose resource does not resolve); only platform administrators read those.
CREATE TABLE audit_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  actor_kind TEXT NOT NULL CHECK (actor_kind IN ('session', 'key', 'anonymous')),
  actor_id TEXT,
  team_id TEXT,
  action TEXT NOT NULL,
  target_type TEXT,
  target_id TEXT,
  outcome TEXT NOT NULL,
  key_creator_user_id TEXT,
  key_scope TEXT CHECK (key_scope IN ('read', 'full')),
  CHECK ((key_creator_user_id IS NULL) = (key_scope IS NULL))
);
CREATE INDEX audit_events_team_at ON audit_events (team_id, at);
CREATE INDEX audit_events_at ON audit_events (at);

-- Queries are counted, not logged: one row per team, hour (UTC, `YYYY-MM-DDTHH`) and kind of caller.
CREATE TABLE team_query_counts (
  team_id TEXT NOT NULL,
  hour TEXT NOT NULL,
  principal_kind TEXT NOT NULL CHECK (principal_kind IN ('session', 'key')),
  count INTEGER NOT NULL,
  PRIMARY KEY (team_id, hour, principal_kind)
) WITHOUT ROWID;

-- Per-team quotas and fair scheduling.
-- Limits: ``ingest_concurrency`` NULL means the deployment default (RAGCENTRE_TEAM_INGEST_CONCURRENCY), 0 pauses
-- the team's ingestion. A budget row caps the tokens one team may spend on one shared provider per UTC day; no
-- row means unlimited. Only platform administrators set either.
CREATE TABLE team_limits (
  team_id TEXT PRIMARY KEY REFERENCES teams(id),
  ingest_concurrency INTEGER CHECK (ingest_concurrency IS NULL OR ingest_concurrency >= 0),
  updated_at TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE team_provider_budgets (
  team_id TEXT NOT NULL REFERENCES teams(id),
  provider_id TEXT NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
  daily_token_budget INTEGER NOT NULL CHECK (daily_token_budget >= 0),
  updated_at TEXT NOT NULL,
  PRIMARY KEY (team_id, provider_id)
) WITHOUT ROWID;

-- What each team spent, per provider and UTC day (`YYYY-MM-DD`): charged on every LLM and embedding call,
-- keyed by the team that owns the corpus the work belongs to, never by the caller. The provider id has no
-- foreign key so a deleted provider leaves the team's history in place.
CREATE TABLE team_usage (
  team_id TEXT NOT NULL REFERENCES teams(id),
  provider_id TEXT NOT NULL,
  day TEXT NOT NULL,
  tokens INTEGER NOT NULL,
  calls INTEGER NOT NULL,
  PRIMARY KEY (team_id, provider_id, day)
) WITHOUT ROWID;

-- When each team last had a run claimed: the claim order is oldest first, never-claimed teams before any.
CREATE TABLE team_claim_state (
  team_id TEXT PRIMARY KEY REFERENCES teams(id),
  last_claimed_at TEXT NOT NULL
) WITHOUT ROWID;
