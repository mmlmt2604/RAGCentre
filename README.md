# RAGCentre

A small, self-hosted retrieval service for building, comparing and evaluating RAG pipelines.

Register your own parser, embedder, vector store and reranker; wire them into pipelines over a
corpus of documents; query them; and compare pipelines with a built-in evaluation harness that
reports which differences are statistically significant. Work is keyed by what it computes, not
by pipeline, so two pipelines that parse the same way share every parse, and changing only the
chunker re-chunks without re-parsing.

Everything runs locally on SQLite: one process, a data directory, and no other services unless
you choose to plug them in.

One deployment can serve a whole organization. Work belongs to teams; people are viewers, editors or
owners of each team they join, sign in with a local account or through OpenID Connect, and see only their
teams' data. Platform administrators publish shared providers that teams can use but never read.
[Running RAGCentre for several teams](docs/teams.md) is the guide for operators.

## Try it

[`examples/quickstart.md`](examples/quickstart.md) builds two pipelines over a small document set,
queries them and evaluates one chunker against another. It needs no API keys, model downloads or
external services and takes a couple of minutes.

```sh
uv sync
uv run ragcentre serve          # API on http://127.0.0.1:8700, data in ./data
```

Or with Docker (builds the web UI; data lives in the `ragcentre-data` volume):

```sh
docker compose up --build   # http://localhost:8700 → "Create your account"
```

Docker Compose enables first-run browser account setup by default and publishes the application
only on localhost. Open the URL and create your account; setup closes once an account exists.
Use `docker compose -p <name> up --build` for a separate installation with its own data volume.
Compose passes the team, session and single sign-on settings from the environment or a `.env` file; the
empty defaults are the server's own (see [docs/teams.md](docs/teams.md)).

To create the account from a shell instead of the browser, run this in the running container:

```sh
docker compose exec -it ragcentre ragcentre account init
```

To disable browser setup, set `RAGCENTRE_ALLOW_REMOTE_SETUP=0` and create the account before
starting the server:

```sh
docker compose run --build --rm -it ragcentre ragcentre account init
RAGCENTRE_ALLOW_REMOTE_SETUP=0 docker compose up --build
```

Before publishing the port beyond localhost, create an account and disable first-run browser setup.

On first run, open the web UI and create your account (username + password) and the first team's name.
The first account is a platform administrator; add the people who own each team under **Admin → Users**
(see [Users and teams](#users-and-teams)). The browser stays signed in with a cookie; **API keys** (minted
on the **Keys** page, one team each) are what the CLI, MCP and scripts use. For a headless or Docker host,
create the account from the server's shell with `ragcentre account init`.

Outside Docker Compose, first-run browser setup is enabled on loopback binds. A non-loopback bind
requires an account (`ragcentre account init`) or an explicit opt-in through
`RAGCENTRE_ALLOW_REMOTE_SETUP=1` or `--allow-no-account`. Only `RAGCENTRE_ALLOW_REMOTE_SETUP=1`
enables browser setup on that bind; `--allow-no-account` only permits startup.

Behind an HTTPS reverse proxy, serve the UI and API on the same public origin. Preserve the public
`Host` header, including a non-default port, and have the proxy overwrite `X-Forwarded-Proto` with
`https`. Set Uvicorn's `FORWARDED_ALLOW_IPS` in the server process to the actual proxy peer IPs
(the default trusts `127.0.0.1`); restrict direct backend access to those peers. Avoid `*` on an
exposed backend. Trusted forwarding makes session cookies Secure and lets cookie-authenticated
mutations match the browser's Origin against the effective HTTPS scheme, host and port. Forwarded
host headers are not used to replace Host. Mutations also require the session's CSRF secret;
malformed, null or mismatched Origin headers are rejected.

Once an account exists, `/v1/docs` and `/v1/openapi.json` require an Authorization header. To read the
schema, run `curl -H "Authorization: Bearer $RAGCENTRE_API_KEY" http://127.0.0.1:8700/v1/openapi.json`
with a full API key.

The example parser services are Compose profiles, so one command also gives you a parser for PDFs,
Office documents and images:

```sh
docker compose --profile docling up --build     # RAGCentre, and Docling on http://docling:8701
```

The other profiles are `mineru`, `paddleocr`, `surya`, `easyocr` and `doctr`. Register the parser with the `base_url`
shown (see [`examples/providers/`](examples/providers/)); each service's README has the details.

## OCR detection

RAGCentre finds parser shims that are running and shows whether their OCR works, on **Providers**, in
the pipeline's parser picker and in the status bar. On a new server, guided setup shows the command
to start a shim and selects it when it answers.

- **Found, not tested:** a shim answers `GET /info`. Nothing has been sent to it. **Add and test OCR**
  registers it.
- **OCR ready:** the shim and its engine read a scanned test page (a page without a text layer) and
  returned its text. A running container or a healthy `/info` is never enough for this.
- Anything else names what failed (shim, engine, or text) and what to do.

It looks on the example shims' ports (8701-8706 and 8710): on loopback, or, when RAGCentre runs in
Docker, at the Compose service names and at `host.docker.internal`. It never scans the network. For a
shim on another computer, add a parser with its URL, or list it:

| Variable | Default | Meaning |
|---|---|---|
| `RAGCENTRE_DISCOVERY_URLS` | `auto` | `auto`, `off`, or comma-separated URLs. `auto,http://gpu-box:8701` keeps both |
| `RAGCENTRE_OCR_RECHECK_SECONDS` | `600` | How often a working engine is re-tested while the UI is open. `0` never |

Each test parses one page with the shim's default options, so it costs one page on a paid engine.
Added parsers are tested when first seen, when they come back or restart, when they are edited, and
on the recheck interval. Nothing runs while the UI is closed.

## Concepts

- **Provider**: a configured parser, chunker, embedder, reranker, language model or vector store. Built in:
  `builtin_text` (Markdown and plain text), `builtin_hash` (a lexical embedder for demos and
  tests) and `sqlite_vec`. Over HTTP: any parser or chunker speaking RAGCentre's protocols, any
  OpenAI-compatible embeddings or chat-completions server, and Cohere/Jina-style rerankers.
  Language model providers support configuration and connection tests. Chunk enrichment and
  answer generation are planned separately. [Language model protocol](docs/protocols/llm-v1.md)
  and [vector stores](#vector-stores).
- **Team**: the owner of corpora, their pipelines, evaluations and API keys. People belong to teams as
  viewers, editors or owners. See [Users and teams](#users-and-teams) and [the operator guide](docs/teams.md).
- **Corpus**: a set of documents with a typed metadata schema for filtering. It belongs to one team.
- **Pipeline**: parse → chunk → embed → index (vector and/or full-text), plus retrieval settings
  (fusion, reranking, neighbour expansion). See [`examples/pipelines/`](examples/pipelines/).
- **Query transform**: an optional step in a pipeline's retrieval settings. A language model turns
  the query into the queries that are actually searched. See [Query transforms](#query-transforms).
- **Evaluation**: a JSON Lines dataset of questions whose answers are named by document, page and
  text, so the same ground truth works for any chunking. Runs compute hit rate, recall,
  precision, nDCG and MRR at several k, with paired-bootstrap confidence intervals between
  pipelines.

## Query transforms

A pipeline can ask a language model provider to reshape the query before searching. Add a
`retrieval.transform` block ([`multi-query.yaml`](examples/pipelines/multi-query.yaml),
[`hyde.yaml`](examples/pipelines/hyde.yaml)):

```yaml
retrieval:
  transform: {mode: multi_query, provider: ollama-chat, n: 3}
```

| `mode` | The model writes | What is searched |
|---|---|---|
| `rewrite` | one clearer query | the rewrite, and the original |
| `multi_query` | up to `n` alternative phrasings | the original and each phrasing |
| `hyde` | up to `n` short passages that would answer the query | vector sources search the passages; keyword sources search the original |
| `decompose` | up to `n` sub-questions | each sub-question, with an equal share of the results |

A transform is off unless you add it. It changes only the query path: indexes are shared with the
pipeline that has no transform, so adding one never re-indexes anything. Settings: `n` (1 to 8,
default 3), `include_original` (default true), `original_weight` and `k` (how the queries of one
source are merged by reciprocal rank fusion) and `instructions` (extra text for the prompt, such as
your documents' vocabulary).

- **Cost.** One language model call before the search of every query that has not been seen before.
  Answers are cached in the data directory per team, so a repeated query from the same team makes no call
  and evaluation runs are repeatable. After the model behind a provider changes, run `ragcentre cache clear --transforms`.
- **Failures are errors.** If the model fails or answers with something unusable, the query fails
  with a 502 naming the provider. It does not quietly search the raw query.
- **Results.** The response lists the generated queries under `transform`. Each result still has one
  rank per source. With `debug: true`, a result also lists which queries found it.
- **Skipping it.** `"transform": false` in a query request (`--no-transform` in the CLI, a toggle on
  the query page, an argument of the MCP `search` tool) searches the query as written. Agents that
  already rewrite their own queries can use it.
- **Measure first.** Create the pipeline next to one without a transform and run
  `ragcentre eval run DATASET PLAIN TRANSFORMED`. Transforms help most on short or differently
  worded queries, and can hurt on exact lookups. Reasoning models may spend their output limit
  thinking and return nothing, which fails the query; the editor warns when a provider allows fewer
  than 512 output tokens.

## Command line

`ragcentre serve` and `ragcentre worker` run the server and workers. Every other command is a
client of the HTTP API (`RAGCENTRE_URL`, default `http://127.0.0.1:8700`; `RAGCENTRE_API_KEY`
once the server has an account). Names or ids are accepted wherever a provider, corpus,
pipeline or dataset is expected, and `ragcentre --json …` prints the API's JSON.

```
ragcentre serve [--host] [--port] [--workers N]
ragcentre worker [--workers N]
ragcentre provider add -f provider.yaml [--shared [--enable-for TEAM]] | list | test NAME | edit NAME -f settings.yaml | delete NAME
ragcentre provider set-secret NAME KEY (--env VAR | --value-stdin)
ragcentre corpus create NAME [--schema schema.yaml] | list | activate CORPUS PIPELINE [--force]
ragcentre docs add CORPUS PATH... [--metadata k=v] [--external-id ID] | list CORPUS | rm ID
ragcentre pipeline create CORPUS -f pipeline.yaml [--dry-run] | list CORPUS | status ID [--watch] | diff A B | archive ID
ragcentre query CORPUS "question" [--pipeline ID] [--top-k N] [--filter JSON] [--no-transform]
ragcentre cache clear --transforms
ragcentre eval import CORPUS NAME file.jsonl | run DATASET PIPELINE... [--wait] | show RUN
ragcentre whoami | team list
ragcentre team create NAME | limits TEAM | budget TEAM PROVIDER | members TEAM      (the last three read the data directory)
ragcentre account init | create-user NAME | create-key | setup-link NAME | reset-password   (data directory)
```

Run `ragcentre COMMAND --help` for details. The CLI sends an API key, and a key belongs to one team, so the
key decides which team a command acts on; `--team SLUG` (or `RAGCENTRE_TEAM`) states the team you expect and
a key from another team is refused. API keys cannot read or change providers, so the `provider` commands
(which need a signed-in owner or platform administrator) are refused with a key: manage providers in the
web UI.

## Settings

| Variable | Default | |
|---|---|---|
| `RAGCENTRE_DATA_DIR` | `./data` | Database, blobs, embedding cache and the default vector store |
| `RAGCENTRE_HOST` / `RAGCENTRE_PORT` | `127.0.0.1` / `8700` | Where `serve` listens |
| `RAGCENTRE_WORKERS` | `4` | Ingestion worker threads |
| `RAGCENTRE_TEAM_INGEST_CONCURRENCY` | unset | Most node runs one team may have running at once (unset: no cap). A platform administrator can set a different cap, or pause ingestion, for one team |
| `RAGCENTRE_ALLOW_REMOTE_SETUP` | unset | Allow first-run account setup in the browser on a non-loopback bind |
| `RAGCENTRE_SECRET_KEY` | unset | Fernet key for storing provider secrets; without it only environment-variable references are allowed |
| `RAGCENTRE_SECRET_ENV_PREFIXES` | `RAGCENTRE_PROVIDER_` | Comma-separated prefixes allowed for provider secret references |
| `RAGCENTRE_EGRESS_ALLOW` | unset | Platform-controlled comma-separated provider hostnames, IP addresses or CIDRs; when set, destinations must match |
| `RAGCENTRE_MAX_UPLOAD_MB` | `200` | Request body size limit, including multipart overhead |
| `RAGCENTRE_MAX_ATTEMPTS` | `5` | Attempts before a retryable failure becomes permanent |
| `RAGCENTRE_LOG_LEVEL` | `INFO` | JSON logs on standard error |
| `RAGCENTRE_AUDIT_RETENTION_DAYS` | `180` | Audit log rows older than this are purged |
| `RAGCENTRE_AUDIT_COUNTER_RETENTION_DAYS` | `365` | Per-hour query counts older than this are purged |
| `RAGCENTRE_AUDIT_MAX_MB` | `1024` | Size cap on the audit tables; the oldest rows go first |
| `RAGCENTRE_AUDIT_DENIED_PER_MINUTE` | `30` | Refused calls and failed logins recorded per caller per minute; the rest are dropped |
| `RAGCENTRE_SESSION_IDLE_SECONDS` | `28800` | A browser session ends after this long without a request (8 hours) |
| `RAGCENTRE_SESSION_ABSOLUTE_SECONDS` | `604800` | A browser session ends this long after sign-in, however active (7 days) |
| `RAGCENTRE_SETUP_LINK_HOURS` | `72` | How long a setup link works |
| `RAGCENTRE_TRUSTED_PROXIES` | unset | Comma-separated IPs or networks of reverse proxies whose `X-Forwarded-For` and `X-Forwarded-Proto` are believed |
| `RAGCENTRE_COOKIE_SECURE` | unset | Set the session cookie `Secure` even over plain HTTP (it is always `Secure` on HTTPS) |
| `RAGCENTRE_OIDC_ISSUER` / `RAGCENTRE_OIDC_CLIENT_ID` / `RAGCENTRE_OIDC_REDIRECT_URI` | unset | Turn on single sign-on: the identity provider's issuer URL, this server's client id there, and the exact URL of `/v1/auth/oidc/callback` as registered with the provider. All three or none |
| `RAGCENTRE_OIDC_CLIENT_SECRET` | unset | The client secret, when the provider issues one (sign-in uses PKCE either way) |
| `RAGCENTRE_OIDC_SCOPES` / `RAGCENTRE_OIDC_GROUPS_CLAIM` | `openid profile email groups` / `groups` | What to ask for and which ID token claim lists a person's groups |
| `RAGCENTRE_OIDC_ADMIN_GROUP` | unset | People in this group are platform administrators for as long as the provider says so. With none set, no group makes anyone one |
| `RAGCENTRE_OIDC_SESSION_SECONDS` | `28800` | A single sign-on session ends this long after sign-in, however active (8 hours) |
| `RAGCENTRE_LOCAL_LOGIN` | `true` | `false` refuses passwords except for local platform administrators; it only takes effect while an administrator who signs in through the provider and a local administrator both exist |

The audit log records who did what in a team (sign-ins, key, provider, corpus, document, pipeline and team
changes, manual retries and evaluation runs, and calls that authorization refused), never a password, key,
secret, query or document text. Queries are counted per team, hour and kind of caller, not logged. Owners read
their team's log at `GET /v1/teams/{id}/audit` and the counts at `GET /v1/teams/{id}/query-counts`; platform
administrators read everything at `GET /v1/audit`. Retention runs when the server starts, hourly while a worker
is idle, and on every `POST /admin/gc` that is not a dry run (a dry run reports what it would purge).

## Users and teams

In a team, viewers read, query and download the original files; editors also change corpora, documents,
pipelines and evaluations; owners also manage the team's providers, members and API keys and read its audit
log. Platform administrators hold no team role and reach every team. The role table, team selection, shared
providers and what they cost, egress, quotas and the limits of this model are in
[docs/teams.md](docs/teams.md).

The first account is created by first-run setup or `ragcentre account init`, and is a platform administrator.
Everyone else is created by a platform administrator, who gets back a one-time setup link: `POST /v1/users`
(username, display name, and optionally a team and role) or `ragcentre account create-user`. Whoever opens the
link chooses a password, joins the team with the role it carries, and is signed in. A link works once, expires
after `RAGCENTRE_SETUP_LINK_HOURS`, is stored only as a hash, and is replaced by a new one issued with
`POST /v1/users/{id}/setup-link` or `ragcentre account setup-link <username>`. An expired link says so; an
unknown, used or replaced one gives the same answer as a made-up one. There is no public registration.

Owners of a team manage its members at `GET /v1/teams/{id}/members`, `PUT` and `DELETE`
`/v1/teams/{id}/members/{username}`, and find people to add with `GET /v1/teams/{id}/member-candidates?q=` (at least
3 characters, rate-limited, username and display name only). A team always keeps an owner. Removing someone
revokes the API keys they made for that team, and their access ends on their next call. Disabling a user
(`PATCH /v1/users/{id}` with `{"status": "disabled"}`) ends their sessions and revokes their keys at once;
enabling them again restores the sign-in, not the keys. `ragcentre team members <team>` lists a team's members.

Every API key belongs to one team and one creator, and expires. Signed-in members mint keys with
`POST /v1/keys`, sending `X-RAGCentre-Team-ID` and `{"name": "search-mcp", "scope": "read"}`. Viewers can
mint `read` keys. Editors and owners can mint `read` or `full` keys, and platform administrators can mint
for any team. `expires_at` accepts an ISO-8601 timestamp with a timezone. Omit it for 90 days. A past expiry
or one more than 365 days away is rejected.

A read key reads and queries. A full key can also change corpora, documents, pipelines and evaluations.
Every request caps these permissions at the creator's current role in the team, so demotion applies at once.
Keys cannot read or manage providers, manage members or manage other keys. Members list and revoke their own keys at `GET /v1/keys`
and `DELETE /v1/keys/{id}`. Owners and platform administrators see and revoke every key in the team.
Creation and list responses include the team name and slug, creator and expiry. The secret is shown only
at creation. Audit rows retain the key's creator id and scope after revocation, never its secret or hash.

From the server's shell, `ragcentre account create-key --creator ana --team search --scope read` mints a
local key named `search-cli` and shows its secret once. Pass a name after `create-key` to choose another,
and `--expires-at` to set its expiry. This command requires access to the server's data directory.
`ragcentre whoami` shows a key's team, name, scope, expiry and current role cap. `ragcentre team list`
lists the caller's teams, or just the pinned team for a key. The CLI accepts `--team` and `RAGCENTRE_TEAM`.
The Python client accepts `team=` and `RAGCENTRE_TEAM`. An explicit selector wins over the environment,
and no team is remembered. A conflicting key selector returns `400 team_conflict` even for a missing team.
An expired, revoked or unknown key returns the same `401` message, including from `GET /v1/auth/whoami`.

Repeated failed sign-ins slow down: after a few misses for one name from one address, or many from one address,
each further attempt from that client waits 1 to 5 seconds. Nobody is locked out, and the right password from
another address is not delayed by someone else's guesses. Behind a reverse proxy list its address in
`RAGCENTRE_TRUSTED_PROXIES`, or every visitor shares the proxy's address.

## Single sign-on

An organisation can let people sign in through its OpenID Connect identity provider; local accounts keep working.
Register this server as a client at the provider (authorization code flow, redirect URI
`https://your-host/v1/auth/oidc/callback`), then set `RAGCENTRE_OIDC_ISSUER`, `RAGCENTRE_OIDC_CLIENT_ID` and
`RAGCENTRE_OIDC_REDIRECT_URI`. The sign-in page then shows a single sign-on button. Requests to the provider's
discovery, key and token endpoints follow the egress policy, so an internal provider has to be named in
`RAGCENTRE_EGRESS_ALLOW`.

- A person is the pair (issuer, subject). The first sign-in creates their user; nothing is ever linked by email or
  username, so a provider account named like an existing local user is a different person.
- Sign-in uses PKCE. `state`, `nonce` and the verifier are kept for ten minutes in this process and tied to the
  browser that started the sign-in by a cookie, so a callback works once and only from that browser. Restarting
  the server abandons sign-ins in progress. The ID token's signature, issuer, audience, expiry and nonce are checked.
- A team maps one provider group to a role (`external_group`, `external_default_role`, set on the admin Teams page
  or `PATCH /v1/teams/{id}`). At each sign-in the person's `idp` memberships are made to match their groups;
  memberships added by hand (`local`) are never touched, and when both exist the higher role applies. A group
  mapped to `owner` gives `editor` unless a platform administrator turned on `external_allow_owner` for that
  team. Losing a group revokes the keys the person made in that team.
- With `RAGCENTRE_OIDC_ADMIN_GROUP` set, members of that group are platform administrators, and stop being
  one at the next sign-in after they leave it; their sessions end at once. Administrators hold no memberships.
- If the provider's token carries no groups claim at all (some providers omit it for people in many groups),
  sign-in succeeds, access stays as it was, and the audit log records `auth.groups_unavailable`.
- A single sign-on session lasts 8 hours from sign-in, whatever the activity. Without SCIM a person removed at the
  provider keeps access for up to 8 hours unless an administrator disables their user, which ends their sessions
  and revokes their keys at once. A disabled user cannot sign in.
- Setting `RAGCENTRE_LOCAL_LOGIN=false` refuses passwords for everyone except local platform administrators
  (the break-glass accounts made with `ragcentre account init` or `create-user --platform-admin`). It only takes
  effect while at least one active administrator who signs in through the provider and one local administrator exist.

The sign-in page tells a person only that single sign-on did not work; the reason is in the server log as
`single sign-on failed` with a fixed `reason` code.

## Providers in a team

Owners create and manage providers for the active team. Signed-in viewers and editors can list and select
available providers. Pipeline planning and execution use the corpus's team, including when a platform
administrator submits the request: a team can use its own providers, `builtin-text`, and shared providers
explicitly enabled for it. Different teams can reuse a provider name; a duplicate name within a team's
available providers is refused.

Platform administrators publish shared providers with `POST /v1/shared-providers` and list them with
`GET /v1/shared-providers`. `PUT /v1/providers/{provider_id}/teams/{team_id}` enables a shared provider for a
team; `DELETE` on the same path revokes access. Revocation is checked before runtime work and cached results.
Administrators edit shared configuration and secrets through the provider management routes. Team owners
cannot change shared providers.

Teams receive only `id`, `name`, `kind`, `type`, `model`, `shared`, `dimensions`, `capabilities`, and
`options_schema` for a shared provider. The UI displays “Managed by your platform administrator”. Shared
summaries exclude endpoints, configuration, fingerprints, secrets, and environment variable names. A team's
connection test returns a pass/fail result and one outcome class: `unreachable`, `rejected_credentials`, or
`other`, with a generic message. Successful checks use `other`; upstream messages and service details are
reserved for platform administrators.

Team-owned `sqlite_vec` and local Chroma providers receive a path under
`<data dir>/stores/<team_id>/<provider_name>`. Omit `path` when creating them; a caller-supplied alternative
path is refused.

A team can own providers that connect through RAGCentre's checked HTTP transport (parser, chunker, embedder,
reranker and language model services and the HTTP vector-store service), the built-in providers, and local
stores. Stores that open their own connections through a database client library (Qdrant, pgvector, Chroma
server or cloud, LanceDB, Redis, Weaviate, Elasticsearch, OpenSearch, Milvus, Pinecone and MongoDB) cannot be
owned by a team: creating, editing or testing one as a team provider is refused with a 422. A platform
administrator publishes them as shared providers (`ragcentre provider add -f FILE --shared --enable-for TEAM`),
which are the administrator's own configuration, and a team that has one enabled uses it like any other shared
provider. `GET /v1/provider-types` reports each type's `transport` (`checked_http`, `local_store`, `builtin` or
`native_remote`); a type that is not classified counts as `native_remote`. A team-owned row of such a type that
already exists is not resolved or connected.

## Security upgrade

Back up the data directory before opening it with schema version 3. To roll back to an older
binary, restore that backup. A data directory made before teams, users and single sign-on were added must
be recreated (the initial database migration changed).

- Set existing provider secrets again after upgrading. The server binds each secret to the
  provider's destination and clears it when the destination changes. Use environment variables
  such as `RAGCENTRE_PROVIDER_OPENAI_API_KEY`, or configure dedicated prefixes for your deployment.
  The API key and encryption key variables cannot be referenced as provider secrets.
- The built-in HTTP transport checks the resolved destination immediately before connecting, blocks
  private, loopback and CGNAT addresses by default, and disables redirects and environment proxies.
  Platform administrators can allow an internal service with `RAGCENTRE_EGRESS_ALLOW`; link-local and
  known cloud metadata addresses remain blocked. A nonempty allowlist also restricts public destinations.
  Stores that use their own database client (Qdrant, pgvector, Chroma server or cloud, LanceDB, Redis,
  Weaviate, Elasticsearch, OpenSearch, Milvus, Pinecone and MongoDB) are not covered by that connect-time
  check, so teams cannot own them; platform administrators publish them as shared providers, and
  `RAGCENTRE_EGRESS_ALLOW` is checked against their configured endpoints when they are saved. Treat a
  shared native store as administrator-trusted configuration, and use network egress controls if the
  client's own reconnects or discovered endpoints must be constrained. OCR services make their own
  upstream connections and need the same controls.
- Local store paths must stay under `<data dir>/stores/`. Team-owned `sqlite_vec` and local Chroma paths
  are assigned automatically as described above.
- Run `ragcentre rebuild-broken-indexes` against the data directory if an index is flagged with a
  legacy name collision. Start the ingestion workers to repopulate it. Old vector collections are
  left for retirement by the store administrator after verifying the rebuild.
- Run ingestion workers to process deletions and old content purges. SQLite 3.42 or later is
  required for FTS secure deletion. Configure retention separately for backups and external
  services.

## Writing your own services

- [`docs/protocols/parser-v1.md`](docs/protocols/parser-v1.md): parse files into the Document IR.
  [`examples/docling_shim/`](examples/docling_shim/) is a complete parser service built on Docling;
  [`mineru_shim/`](examples/mineru_shim/), [`paddleocr_shim/`](examples/paddleocr_shim/) and
  [`surya_shim/`](examples/surya_shim/) do the same for MinerU, PaddleOCR and Surya, on a small
  shared package, [`shimkit/`](examples/shimkit/). Each can run its engine in-process or call a server
  you already run (docling-serve, a MinerU API server, PaddleX serving, a Surya inference server), takes
  typed options, and parses long documents as background jobs. For plain OCR of scans and photos,
  [`easyocr_shim/`](examples/easyocr_shim/) and [`doctr_shim/`](examples/doctr_shim/) wrap EasyOCR and
  docTR, which read text lines only; the shims group the lines into paragraphs and can guess headings.
  [`docs/protocols/parser-shim-guide.md`](docs/protocols/parser-shim-guide.md) shows how to plug in
  another engine, and `ragcentre parser check <url>` tells you whether a service is usable and which
  RAGCentre features its output feeds.
- [`docs/protocols/chunker-v1.md`](docs/protocols/chunker-v1.md): custom chunking.
- [`docs/protocols/embedder-v1.md`](docs/protocols/embedder-v1.md): OpenAI-compatible embeddings.
- [`docs/protocols/reranker-v1.md`](docs/protocols/reranker-v1.md): Cohere/Jina-style reranking.

### Vector stores

`sqlite_vec` works out of the box. Every other store needs its optional extra
(`pip install "ragcentre[qdrant]"`, and so on); RAGCentre does not install them, and using a store
whose extra is missing fails with an error naming it. Secrets (API keys, connection strings) are
never written in a provider file: reference an environment variable (`secrets: {api_key: {env: NAME}}`)
or set a stored value with `ragcentre provider set-secret`. Each store has an example provider file
under [`examples/providers/`](examples/providers/). Register `sqlite_vec`, local Chroma and the HTTP
vector-store service with `ragcentre provider add -f FILE`; register every other store as a shared provider with
`ragcentre provider add -f FILE --shared --enable-for TEAM`, as described under providers in a team.

For Docker Compose, select the client extras when building the application image. The default is
empty, so optional clients are installed only when selected:

```sh
# Include the Chroma client in this installation's application image.
RAGCENTRE_EXTRAS=chroma docker compose -p ragcentre-fresh up -d --build ragcentre

# Include several clients: comma-separated package extra names.
RAGCENTRE_EXTRAS=chroma,qdrant docker compose -p ragcentre-fresh build ragcentre
```

Keep `RAGCENTRE_EXTRAS=chroma` (or your selected list) in Compose's `.env` file to retain the
selection on future builds. Existing account and document volumes are preserved when rebuilding.
For a direct Docker build, use `docker build --build-arg RAGCENTRE_EXTRAS=chroma -t ragcentre:chroma .`.
Selecting a provider in the web UI does not install dependencies; changing the extras requires a
new image build. Chroma's server still runs separately. With the test server published on host
port 58000, use `{"mode": "http", "host": "host.docker.internal", "port": 58000, "ssl": false}`
from the application container; if both services share a Docker network, use its service name and
internal port instead. A container's `localhost` refers to that container.

<!-- vector-stores:start -->
| Type | Install | Metrics | Exact filters | Consistency | Max dim | Max batch | Config example | Details |
|---|---|---|---|---|---|---|---|---|
| `sqlite_vec` | built in | cosine, l2 | yes | immediate | none known | 1,000 | `{"prefix": "staging_"}` | [example](examples/providers/sqlite-vec-prefixed.yaml) |
| `qdrant` | `ragcentre[qdrant]` | cosine, dot, l2 | yes | immediate | none known | 256 | `{"url": "https://HOST:6333", "quantization": "scalar"}` | [example](examples/providers/qdrant-cloud.yaml) |
| `pgvector` | `ragcentre[pgvector]` | cosine, dot, l2 | yes | immediate | 16,000 | 500 | `{"vector_type": "halfvec", "hnsw_m": 16}` | [example](examples/providers/pgvector-halfvec.yaml) |
| `chroma` | `ragcentre[chroma]` | cosine, dot, l2 | yes | immediate | none known | 1,000 | `{"mode": "http", "host": "localhost", "port": 8000}` | [example](examples/providers/chroma-http.yaml) |
| `lancedb` | `ragcentre[lancedb]` | cosine, dot, l2 | yes | immediate | none known | 1,000 | `{"uri": "lancedb", "index_type": "IVF_FLAT"}` | [example](examples/providers/lancedb-local.yaml) |
| `redis` | `ragcentre[redis]` | cosine, dot, l2 | yes | immediate | none known | 256 | `{"url": "redis://localhost:6379/0", "algorithm": "hnsw"}` | [example](examples/providers/redis-hnsw.yaml) |
| `weaviate` | `ragcentre[weaviate]` | cosine, dot, l2 | yes | immediate | 65,535 | 256 | `{"url": "http://localhost:8080"}` | [example](examples/providers/weaviate.yaml) |
| `elasticsearch` | `ragcentre[elasticsearch]` | cosine, dot, l2 | yes | immediate | 4,096 | 500 | `{"url": "https://localhost:9200", "index_options": "hnsw"}` | [example](examples/providers/elasticsearch.yaml) |
| `opensearch` | `ragcentre[opensearch]` | cosine, dot, l2 | yes | immediate | 16,000 | 500 | `{"url": "https://localhost:9200", "engine": "faiss"}` | [example](examples/providers/opensearch.yaml) |
| `milvus` | `ragcentre[milvus]` | cosine, dot, l2 | yes | immediate | 32,768 | 256 | `{"uri": "milvus.db", "index_type": "FLAT"}` | [example](examples/providers/milvus-lite.yaml) |
| `pinecone` | `ragcentre[pinecone]` | cosine, dot, l2 | **no** | **eventual** | 20,000 | 1,000 | `{"index_name": "ragcentre"}` | [example](examples/providers/pinecone.yaml) |
| `mongodb` | `ragcentre[mongodb]` | cosine, l2 | **no** | **eventual** | 8,192 | 500 | `{"database": "ragcentre", "exact": false}` | [example](examples/providers/mongodb-atlas.yaml) |
| `http` | built in | cosine, dot, l2 | yes | immediate | none known | 1,000 | `{"url": "http://127.0.0.1:8702"}` | [example](examples/providers/http-vector-store.yaml), [protocol](docs/protocols/vector-store-v1.md) |

The guarantees are each type's best case. An instance can report less: `http` reads them from the service's `/info`, Pinecone's depend on the index, Chroma Cloud takes 300 records per write, LanceDB Cloud (`db://`) is eventually consistent without exact filters, and MongoDB with `exact: true` filters exactly. `ragcentre store check` shows what a live store gives. Filters are exact when a filtered search returns `k` matches whenever `k` exist; “eventual” consistency means a write may not be searchable at once.
<!-- vector-stores:end -->

This table is generated from the store registry (`ragcentre store list --markdown`), and a test
fails when it drifts. `ragcentre store list` shows the same facts in the terminal, and
`ragcentre store check` writes to a temporary collection on a live store and reports which
guarantees it really gives. The web UI shows a type's guarantees and warnings when you create a
provider. HTTP stores capture their service name, version and actual capabilities from `/info`;
the provider detail page uses those reported capabilities, and a connection test refreshes them.

pgvector retries a short filtered HNSW result with an exact scan over matching rows, preserving
filtered result counts even when scan limits are reached. Quantized Elasticsearch indexes require
8.18 or later for full-precision score rescoring. MongoDB filter metadata and integer operands must
stay within ±2⁵³, where its search index preserves numeric comparisons. Milvus coordinates schema
changes across worker processes on one host; separate hosts must use separate prefixes or serialize
schema changes externally. Back up Pinecone's local collection catalog with the RAGCentre data directory.
The [Milvus, Weaviate and Pinecone guide](docs/vector-database-integrations.md) covers deployment,
collection ownership, configuration examples and validation.

To add a store, follow the [adapter guide](docs/protocols/vector-store-adapter-guide.md): publish a
`VectorStoreType` through the `ragcentre.vector_stores` entry point and pass
`ragcentre.testing.vector_store_contract`. A service in any language can also speak the
[`ragcentre.vector_store/v1`](docs/protocols/vector-store-v1.md) HTTP protocol (see the
[shim guide](docs/protocols/vector-store-shim-guide.md) and the reference shim in
[`examples/vector_store_shims/memory/`](examples/vector_store_shims/memory/)) and register as an
`http` store.

## Web UI

`ragcentre serve` also serves the web UI at `/` when it has been built into
`src/ragcentre/ui_dist/` (released wheels include it; a source checkout needs one build). Without
a build, `/` explains how to make one. The UI signs you in with your account, switches between your teams, and the **Keys** page
mints the `read`/`full` keys that MCP, the CLI and scripts use.

```sh
cd ui
npm ci
npm run dev          # http://localhost:5173 against the built-in mock API (no backend needed)
npm run dev:live     # the same, proxying /v1 to a server on 127.0.0.1:8700
npm run build        # production build into ../src/ragcentre/ui_dist
npm run e2e          # Playwright against a real `ragcentre serve` (after `npm run build`)
```

`ui/src/api/types.ts` is the hand-written API contract. `npm run types:api` regenerates
`ui/src/api/generated/openapi.ts` from the backend, and `npm run typecheck` fails if the two
disagree (`ui/src/api/contract-check.ts`); CI runs both.

### Releasing

Build the UI first, then the wheel, so the wheel contains it:

```sh
(cd ui && npm ci && npm run build)
uv build
```

## Development

```sh
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
uv run mypy
```

The pgvector tests are marked `integration` and need PostgreSQL with pgvector:

```sh
docker compose -f tests/docker-compose.yml up -d --wait
uv run pytest -m integration
docker compose -f tests/docker-compose.yml down
```

The parser shims describe how each engine maps to the Document IR in their own READMEs:
[`mineru_shim`](examples/mineru_shim/), [`paddleocr_shim`](examples/paddleocr_shim/),
[`surya_shim`](examples/surya_shim/), [`easyocr_shim`](examples/easyocr_shim/) and
[`doctr_shim`](examples/doctr_shim/). Working plans and design notes are kept locally, not in the
repository.
