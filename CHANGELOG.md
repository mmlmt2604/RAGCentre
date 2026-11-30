# Changelog

## Unreleased

- Add the operator guide `docs/teams.md` (roles, team selection, single sign-on, sessions and deprovisioning,
  shared providers and what they cost without deduplication, keys, egress, quotas, original files, the limits of
  team-level access, audit) and bring the README and quickstart in line with accounts, teams and team keys. The
  quickstart now creates an account and a team key first, and adds its two providers in the web UI, because
  API keys cannot read or change providers. Compose passes through the team, sign-on, session and proxy
  settings with the defaults the server already uses.

- Add single sign-on through an OpenID Connect provider (authorization code flow with PKCE, ID tokens checked with
  `joserfc`). People are identified by issuer and subject, never linked by email or username. Provider groups
  map to team roles as `idp` memberships at each sign-in and never change `local` ones; a group gives `owner`
  only where a platform administrator set `external_allow_owner`; `RAGCENTRE_OIDC_ADMIN_GROUP` makes platform
  administrators. A token without a groups claim leaves access as it was and records `auth.groups_unavailable`.
  Single sign-on sessions last 8 hours. `RAGCENTRE_LOCAL_LOGIN=false` limits passwords to local platform
  administrators once a provider administrator exists. Adds the `user_identities` table to the initial migration;
  recreate data directories from older builds.

- Add the team web UI. A switcher chooses the active team (a resource page uses the resource's own team and says
  so when it changes), the status bar shows your role, and write controls appear only for roles that have them.
  New pages: Members and the join page for setup links (owners), Keys (members, with the team, scope, creator and
  expiry shown), Audit (owners), and Admin with Teams (including the group mapping and owner allowance), Users
  (create, disable, reissue links) and Shared providers (publish, enable per team). The account states
  (no team yet, archived team, disabled user, expired session, removed from a team) have their own messages, and
  cached data is dropped when the signed-in user or team changes.

- Add per-team quotas and fair scheduling. Workers claim runs one team at a time, the team that was served
  least recently first, so a team with a large backlog no longer delays another team's work. Platform
  administrators can cap a team's concurrent runs or pause its ingestion (`PUT /v1/teams/{id}/limits`,
  `ragcentre team limits TEAM --ingest-concurrency N`; `RAGCENTRE_TEAM_INGEST_CONCURRENCY` sets the default) and
  set a daily token budget per team on a shared provider (`PUT /v1/teams/{id}/provider-budgets/{provider_id}`,
  `ragcentre team budget TEAM PROVIDER --daily-tokens N`). Every LLM and embedding call is charged to the team that
  owns the corpus; a team's owners read their own spend, budgets and queue at `GET /v1/teams/{id}/usage`. A run that
  would pass a budget stops with `llm_budget_exceeded`, naming only that team's own spend. This amends the initial
  migrations; recreate data directories from older builds.

- Stores that open their own connections through a database client (Qdrant, pgvector, Chroma server or cloud,
  LanceDB, Redis, Weaviate, Elasticsearch, OpenSearch, Milvus, Pinecone, MongoDB) can no longer be team providers,
  because connect-time egress checks cannot apply to them. Creating, editing or testing one as a team provider
  returns 422, and an existing team-owned row of such a type is refused at planning and at runtime. Platform
  administrators publish them with `POST /v1/shared-providers` or `ragcentre provider add --shared --enable-for TEAM`,
  and teams use them once enabled. Teams keep the HTTP provider types, the built-in providers, `sqlite_vec` and
  local Chroma. `GET /v1/provider-types` reports each type's `transport`, and an unclassified type counts as native.
  The provider form and first-run store step offer teams only the types they can own.

- Add team-owned providers and shared providers. Owners create and manage their team's providers and secrets;
  a provider name only has to be unique within a team. Platform administrators publish shared providers
  (`POST /v1/shared-providers`) and enable them per team (`PUT /v1/providers/{id}/teams/{team_id}`); a team that
  has one uses it but is never sent its endpoint, configuration or secrets, and a team's connection test reports
  only pass or fail and `unreachable`, `rejected_credentials` or `other`. Pipelines resolve providers through the
  corpus's team, also when a platform administrator makes the request. Team-owned `sqlite_vec` and local Chroma
  stores live under `<data dir>/stores/<team id>/<name>`, and a path supplied by the team is refused. The HTTP
  transport now refuses loopback, private, carrier-grade NAT, link-local and metadata addresses unless
  `RAGCENTRE_EGRESS_ALLOW` lists them, and a non-empty list restricts public destinations too. This changes the
  initial database migration: recreate a data directory made by an earlier build.

- Require a team, creator and expiry for every API key. Expiry defaults to 90 days and cannot exceed 365 days.
  Viewers can mint read keys. Editors and owners can mint read or full keys. Members list and revoke their own
  keys; owners and platform administrators can manage every key in the team. A key's permissions follow its
  creator's current role on every request, and keys never manage providers, members or keys. Expired, revoked
  and unknown keys receive the same 401 message. Key creation, list and audit responses carry creator and scope
  metadata without the secret. This amends the initial migration; recreate data directories from older builds.
- Add `ragcentre whoami` and local `ragcentre account create-key --creator USER --team TEAM --scope read`
  (`--expires-at` sets an absolute expiry). `GET /v1/teams` and `ragcentre team list` list the caller's teams,
  or a key's pinned team. `GET /v1/auth/whoami` reports key identity, team, expiry and current role cap, or the
  signed-in user and their memberships. The Python client honors `RAGCENTRE_TEAM`. MCP names the team, key and
  scope at startup and in `list_corpora`, and accepts `--team` or `RAGCENTRE_TEAM` to confirm the pinned team.

- Add users and setup links. The first account is still created by first-run setup or `ragcentre account init`;
  further users are created by platform administrators with `POST /v1/users` (or `ragcentre account create-user`),
  which returns a one-time setup link (72 hours by default, `RAGCENTRE_SETUP_LINK_HOURS`) that sets the password,
  grants the team and role it carries, and signs the person in. `GET /v1/users`, `GET` and `PATCH /v1/users/{id}`
  list, rename, disable and re-enable users; disabling ends their sessions and revokes their keys in one
  transaction. `POST /v1/users/{id}/setup-link` replaces an unused link. Team owners manage members at
  `/v1/teams/{id}/members`, find people at `/v1/teams/{id}/member-candidates`, and a team never loses its last
  owner. Removing a member revokes the keys they made for the team. New audit actions: `user.create`,
  `user.update`, `user.disable`, `user.enable`, `setup_link.create`, `setup_link.redeem`, `setup_link.failed`,
  `membership.set`, `membership.remove`. This changes the initial database migration: recreate a data directory
  made by an earlier build.
- Browser sessions end after 8 hours idle or 7 days (`RAGCENTRE_SESSION_IDLE_SECONDS`,
  `RAGCENTRE_SESSION_ABSOLUTE_SECONDS`), and a person whose session ended is told so (`session_expired`,
  `user_disabled`). The hard lockout after failed sign-ins is replaced by a progressive delay per name and
  address, and `RAGCENTRE_TRUSTED_PROXIES` names the proxies whose forwarded address and scheme are believed.
  The session cookie is `Secure` on HTTPS or with `RAGCENTRE_COOKIE_SECURE`, and its lifetime is now 7 days.
- Add an audit log. Team owners read who did what in their team at `GET /v1/teams/{id}/audit` (newest first,
  filterable by `action`, `actor_id`, `actor_kind`, `since` and `until`), and platform administrators read every
  team's events, and the ones that belong to no team, at `GET /v1/audit`. It records sign-ins and failed
  sign-ins, sign-out, password changes, key, provider, provider secret, corpus, document, pipeline, evaluation
  and team changes (archiving included), manual retries and evaluation runs, maintenance, and authenticated
  calls that authorization refused (403, a 404 for another team's resource, `team_conflict`, archived team).
  A row holds an actor id, a team id, an action, a typed target id and an outcome; it never holds a password,
  key, provider secret, query or document text. Refused calls are recorded at most
  `RAGCENTRE_AUDIT_DENIED_PER_MINUTE` (30) times a minute per caller, and calls with no credential are not
  recorded. Queries are not logged: `GET /v1/teams/{id}/query-counts` gives per-hour counts by session or key.
  Rows older than `RAGCENTRE_AUDIT_RETENTION_DAYS` (180) and counts older than
  `RAGCENTRE_AUDIT_COUNTER_RETENTION_DAYS` (365) are purged at startup, hourly while a worker is idle, and by
  `POST /v1/admin/gc`; the oldest rows go first when the tables pass `RAGCENTRE_AUDIT_MAX_MB` (1024). The GC
  report gains `audit_event_count` and `audit_counter_count`. This changes the initial database migration:
  recreate a data directory made by an earlier build.
- Add teams. A corpus belongs to one team, and corpus names are unique within a team, so two teams can
  each have a corpus called `docs`. First-run setup and `ragcentre account init` (or `--team-name`) ask for
  the first team's name. Platform administrators manage teams with `GET/POST /v1/teams` and
  `GET/PATCH /v1/teams/{id}`, or `ragcentre team list` and `ragcentre team create`. Corpus responses carry
  `team_id`. `GET` and `POST /v1/corpora` act for the team named in the `X-RAGCentre-Team-ID` header (an id
  or a slug); a signed-in user must send it (the API answers `400 team_required` with the caller's own
  teams), and only first-run access before any account exists may leave it out while one team exists. The CLI takes `--team <slug|id>` or `RAGCENTRE_TEAM` and
  remembers nothing. Routes that take a corpus, document, pipeline, dataset, run or chunk id now answer 404
  when it does not exist. This changes the initial database migration: recreate a data directory made by an
  earlier build.
- Add team membership and roles. A user is a viewer, editor or owner of each team they belong to, or a platform
  administrator who reaches every team. The role is read from the database on every request, so removing or
  demoting someone applies on their next call. Viewers read, query and download originals; editors also change
  corpora, documents, pipelines and evaluations; owners also manage the team's API keys. `/v1/teams`
  stays with platform administrators. A user in one team gets `404` for another team's data, the same
  answer as for an id that does not exist, and `403 forbidden` (or `403 team_archived`) for what their role
  does not allow. Every API key is tied to one team: a key made before this change has none and is refused until
  it is replaced, `POST /v1/keys` stamps the team in the header, and a different team in the header gives
  `400 team_conflict`. `GET /v1/auth/me` lists `memberships`, and `GET /v1/auth/whoami` adds `team_id` and
  `team_name` for a key. API responses now carry `Cache-Control: no-store` and `Vary: X-RAGCentre-Team-ID`.
  This changes the initial database
  migration: recreate a data directory made by an earlier build.
- Isolate pipelines and caches per team. The owning team of a corpus is part of every node fingerprint, the
  parse cache key, and the key of the embedding, language-model and query-transform caches, so one team's
  document text and queries are never sent to a provider through another team's node, never answered from
  another team's cache, and never reported as a cache hit. Before this, two teams that built the same
  configuration on providers with the same model and settings shared a node, and the second team's text went
  to the first team's endpoint. The cost is that two teams on one shared provider each pay for the same
  text; raw uploaded files stay stored once. This changes node fingerprints, the initial database migration
  and the cache file layout: recreate a data directory made by an earlier build. A cache file in the old
  layout is emptied when the server starts, and spend counts are kept.
- Remove the `RAGCENTRE_API_TOKEN` server credential and the `admin_token` principal. Nothing reads the
  variable now, and `GET /v1/auth/whoami` no longer reports `kind: "admin_token"`. Create the first
  account in the browser on a loopback bind, or with `ragcentre account init` (in Compose,
  `docker compose exec -it ragcentre ragcentre account init`), then mint an API key under Account.
- The CLI and `ragcentre-mcp` read that key from `RAGCENTRE_API_KEY`. They no longer read
  `RAGCENTRE_API_TOKEN`, so rename the variable wherever a client sets it.
- Rename `ragcentre serve --allow-no-token` to `--allow-no-account`. A non-loopback bind still needs an
  existing account unless you pass it or set `RAGCENTRE_ALLOW_REMOTE_SETUP=1`.

## 0.0.4

- Add chunk enrichment. An `enrich` pipeline node asks an `llm` provider for a short text per chunk
  (`situate`, `summary`, `keywords` or `questions`, or your own prompt) and stores it beside the chunk,
  so chunk ids do not change and enriched and plain sources still fuse. Embedding, keyword indexing,
  reranking and query results use the enriched text; results gain `enrichment` and the response
  `enriched_sources`. Enrich nodes may stack; at most one may feed the retrieval sources.
- Add the `llm` provider kind with an `openai_compatible` type (`POST /chat/completions`, with images,
  JSON mode and reasoning-model support). Configure and test it through the API, CLI or web UI.
  Enrichment answers are cached by provider fingerprint and request, and `max_tokens_per_run` and
  `daily_token_budget` stop a run before it spends more than you allow. See `docs/protocols/llm-v1.md`.
- The pipeline builder has an optional Enrich column, and chunks, query results and pipeline diffs show
  the enrichment. Database migration 0004 adds the `chunk_enrichments` table.
- First-run setup creates a corpus and its first pipeline, guides you through starting an OCR shim, and selects it when it answers.
- Add optional query transforms to a pipeline's retrieval settings: rewriting, multi-query, HyDE and
  decomposition with a language model provider. A transform adds no indexing work, caches its
  answers, can be skipped per request, and shows the generated queries in the API, CLI, MCP search
  tool and web UI. `ragcentre cache clear --transforms` forgets cached answers.
- Add CLI commands to edit provider settings and delete unused providers.

## 0.0.3

- Harden API request handling, outbound provider access, provider secret scoping,
  corpus isolation, and document cleanup.
- Add a standalone RAGCentre MCP server with stdio and Streamable HTTP transports.
- Detect running OCR shims and show whether their engine works, proven by a scanned test page, on
  Providers, in the pipeline parser picker and in the status bar, with one-click setup.
- shimkit reports an optional `engine` object on `GET /info`. The Docling shim's remote mode keeps its
  version and reports `unreachable` while docling-serve is down.
- Fix OCR in the Docling shim image: install onnxruntime so RapidOCR uses the models in its wheel, and
  check at build time that it reads text offline. The shim is now 0.3.1 because its output changes, so
  a provider pinned to 0.3.0 must be created again.

## 0.0.2

- Add HTTP vector-store services and adapters for LanceDB, Redis, Milvus, Weaviate,
  Pinecone, Elasticsearch, OpenSearch and MongoDB Atlas Vector Search.
- Expand Qdrant, pgvector, Chroma and sqlite-vec deployment and index options, with
  per-instance capabilities, collection catalogs and compatibility checks.
- Add `ragcentre store list`, live `ragcentre store check`, deep provider checks,
  provider examples and capability details in the web UI.
- Add asynchronous parser jobs, remote parser engine modes, typed parser options
  and richer document mapping for the existing parser services.
- Add EasyOCR and docTR parser services with streaming page rendering, shared text
  layout helpers, Docker Compose profiles and protocol examples.
- Improve catalog concurrency, upgrade handling and adapter regression coverage;
  fix CI checks for optional clients and the shared Docling shim dependency.

## 0.0.1

- Initial retrieval service, web UI, evaluation harness and Docker deployment.
