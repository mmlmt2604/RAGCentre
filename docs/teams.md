# Running RAGCentre for several teams

One RAGCentre deployment serves one organization, split into teams. A team sees and changes only its own
corpora, documents, pipelines, evaluations and API keys. People sign in with a local account or through
your OpenID Connect identity provider. Platform administrators publish shared providers that teams can use
but never read.

This page is for the people who deploy and run it. The [README](../README.md) has the settings table and
the command line.

- [Roles](#roles)
- [Setting up](#setting-up)
- [Choosing a team](#choosing-a-team)
- [Single sign-on](#single-sign-on)
- [Sessions and ending access](#sessions-and-ending-access)
- [Shared providers and what they cost](#shared-providers-and-what-they-cost)
- [API keys](#api-keys)
- [Egress policy](#egress-policy)
- [Ingest concurrency and token budgets](#ingest-concurrency-and-token-budgets)
- [Original files](#original-files)
- [What access control does not cover](#what-access-control-does-not-cover)
- [Audit log](#audit-log)
- [Retiring teams and people](#retiring-teams-and-people)
- [Limits](#limits)

## Roles

A person holds one role in each team they belong to: viewer, editor or owner. Platform administrators are
separate: they hold no memberships and reach every team. The role is read from the database on every
request, so removing or demoting someone applies on their next call.

| Can | Viewer | Editor | Owner | Platform administrator |
|---|---|---|---|---|
| Read corpora, documents, pipelines and evaluations; query; download original files | yes | yes | yes | every team |
| List and choose providers available to the team | yes | yes | yes | every team |
| Create `read` API keys; list and revoke their own keys | yes | yes | yes | every team |
| Create `full` API keys | no | yes | yes | every team |
| Change corpora, documents, pipelines, runs and evaluations | no | yes | yes | every team |
| Create and change the team's own providers and their secrets | no | no | yes | every team |
| Add, change and remove members; list and revoke every key of the team | no | no | yes | every team |
| Read the team's audit log, query counts and usage | no | no | yes | every team |
| Create teams, users and setup links; map identity-provider groups; publish and enable shared providers; set team limits and budgets; maintenance (garbage collection, cache clear, OCR discovery) | no | no | no | yes |

A team always keeps at least one owner. An API key never manages providers, members or keys, whatever its
scope (see [API keys](#api-keys)).

A person who belongs to no team and is not a platform administrator can sign in but sees no teams, and
their requests are refused ("You are not a member of any team yet") until someone adds them.

## Setting up

1. Create the first account from a shell on the server, or in the browser on the first visit:

   ```sh
   ragcentre account init              # asks for a username, password and the first team's name
   # Compose: docker compose exec -it ragcentre ragcentre account init
   ```

   The first account is a platform administrator. Administrators hold no team memberships, so the first team
   exists but has no members yet. First-run browser setup closes once an account exists. A non-loopback bind
   needs an existing account; see the README for `RAGCENTRE_ALLOW_REMOTE_SETUP`.

2. Create the people who own each team, and any more teams (platform administrators):

   ```sh
   ragcentre account create-user ana --display-name "Ana" --team search --role owner
   ragcentre team create legal
   ragcentre account create-user ben --display-name "Ben" --team legal --role owner
   ```

   `create-user` prints a one-time setup link (`POST /v1/users` returns the same). Whoever opens it chooses
   a password, joins the team with the role the link carries and is signed in. A link works once, lasts
   `RAGCENTRE_SETUP_LINK_HOURS` (72 by default) and can be replaced with `ragcentre account setup-link NAME`
   or `POST /v1/users/{id}/setup-link`. There is no public registration.

3. Owners add the rest of their team from the **Members** page, or with `PUT /v1/teams/{id}/members/{username}`
   and `{"role": "editor"}`. Someone can belong to several teams with a different role in each.

4. Put the server behind HTTPS before real people use it. Serve the UI and API on one public origin, set
   `RAGCENTRE_TRUSTED_PROXIES` to your proxy's address so sign-in throttling sees real client addresses and
   the session cookie is `Secure`, or set `RAGCENTRE_COOKIE_SECURE=true`. The README's reverse-proxy
   paragraph lists what the proxy must forward.

Repeated failed sign-ins slow down (each further attempt waits 1 to 5 seconds); nobody is locked out, and
the right password from another address is not delayed.

## Choosing a team

- Routes that name a corpus, document, pipeline, dataset, run, chunk, provider or key by id belong to that
  resource's team. No selector is involved: the server looks the team up from the id.
- The collection routes that have no id, `GET` and `POST` on `/v1/corpora`, `/v1/providers` and
  `/v1/keys`, need to be told which team to act for. A signed-in session sends `X-RAGCentre-Team-ID` with a
  team id or slug, always, even for a person who belongs to one team. Without it the answer is
  `400 team_required`, and its body lists the caller's teams. A team the caller is not in answers 404.
- An API key belongs to one team. Leave the header out, or repeat the key's own team. Any other value is
  `400 team_conflict`, identical for a real team and a made-up one.
- The CLI takes `--team <slug|id>` or `RAGCENTRE_TEAM`; the flag wins and no team is remembered between
  commands. `ragcentre whoami` shows who you are and, for a key, its team and scope; `ragcentre team list`
  lists your teams. The Python client takes `team=`. `ragcentre-mcp` prints
  `Connected to team <name> as key <name> (read)` at startup, and `list_corpora` repeats the identity;
  `--team` makes it refuse a key from a different team.
- The web UI has a team switcher. On a resource page the active team is that resource's team, and the page
  says so when it changes.
- Another team's resource and one that does not exist both answer 404, with the same wording apart from the id.
  A resource in your own team that your role does not allow answers 403 `forbidden` and names your role
  ("You are a viewer in team search. Editors and owners can upload documents.").
- Every authenticated API response carries `Cache-Control: no-store` and `Vary: X-RAGCentre-Team-ID`.

## Single sign-on

Local accounts stay available. To add sign-in through an OpenID Connect provider, register RAGCentre there as
a client (authorization code flow; redirect URI `https://your-host/v1/auth/oidc/callback`) and set:

| Variable | |
|---|---|
| `RAGCENTRE_OIDC_ISSUER`, `RAGCENTRE_OIDC_CLIENT_ID`, `RAGCENTRE_OIDC_REDIRECT_URI` | All three or none. The redirect URI must be exactly the one registered at the provider. |
| `RAGCENTRE_OIDC_CLIENT_SECRET` | If the provider issues one. Sign-in uses PKCE either way. |
| `RAGCENTRE_OIDC_SCOPES` | Default `openid profile email groups`. |
| `RAGCENTRE_OIDC_GROUPS_CLAIM` | Default `groups`: the ID token claim that lists a person's groups. |
| `RAGCENTRE_OIDC_ADMIN_GROUP` | Members of this group are platform administrators. Unset, no group makes anyone one. |
| `RAGCENTRE_OIDC_SESSION_SECONDS` | Default 28800 (8 hours). |
| `RAGCENTRE_LOCAL_LOGIN` | Default `true`. See below. |

The sign-in page then offers a single sign-on button. Discovery, key and token requests go through the
[egress policy](#egress-policy), so a provider on a private address must be named in `RAGCENTRE_EGRESS_ALLOW`.
A failed sign-in tells the person only that single sign-on did not work; the reason is in the server log as
`single sign-on failed` with a fixed `reason` code.

**Who a person is.** The pair (issuer, subject). The first sign-in creates a user, named from the provider's
`preferred_username` (or the part of `email` before the `@`). Nothing is ever linked by name or email, so a
provider account called like an existing local user is a different person.

**Mapping groups to teams.** On the **Teams** admin page (or `PATCH /v1/teams/{id}` with `external_group`
and `external_default_role`) a platform administrator maps one provider group to a role in a team. At each
sign-in the person's `idp` memberships are made to match their groups. Memberships added by hand (`local`)
are never touched, and when both exist the higher role applies.

**Owner allowance.** A group mapped to `owner` gives `editor` unless a platform administrator also turned on
`external_allow_owner` for that team. A directory group cannot make someone an owner by accident.

**Administrator group.** With `RAGCENTRE_OIDC_ADMIN_GROUP` set, members of that group are platform
administrators, and stop being one at the next sign-in after they leave it (their sessions end at once).
With it unset, sign-in never grants or clears the administrator flag, so an administrator made by hand
stays one.

**Providers that omit groups.** If the ID token has no groups claim at all (some providers do this for
people in many groups), sign-in succeeds, access stays as it was, and the audit log records
`auth.groups_unavailable`.

**Turning local login off.** `RAGCENTRE_LOCAL_LOGIN=false` refuses passwords for everyone except local
platform administrators. It takes effect only while the deployment has both an active administrator who signs
in through the provider and an active local administrator (made with `ragcentre account init` or
`ragcentre account create-user NAME --platform-admin`). That local administrator is your break-glass
account: keep its password somewhere safe, because it is the only password that still works if the provider
is down. Without both, the setting is ignored and passwords keep working, so it cannot lock everyone out.

## Sessions and ending access

| | Lifetime |
|---|---|
| Local account session | Ends after 8 hours without a request (`RAGCENTRE_SESSION_IDLE_SECONDS`), and 7 days after sign-in at the latest (`RAGCENTRE_SESSION_ABSOLUTE_SECONDS`) |
| Single sign-on session | Ends 8 hours after sign-in, however active (`RAGCENTRE_OIDC_SESSION_SECONDS`) |
| API key | Expires at its `expires_at`: 90 days by default, 365 at most |
| Setup link | `RAGCENTRE_SETUP_LINK_HOURS` (72 by default), once |

**Deprovisioning without SCIM.** RAGCentre learns what the provider thinks of a person only when they sign
in. Someone removed at the provider can keep using a session they already have for up to 8 hours, and a
group they lose is not removed from their team until they would next sign in, which they cannot. Their API
keys keep working until the key expires. To cut someone off at once, a platform administrator disables the
user (`PATCH /v1/users/{id}` with `{"status": "disabled"}` or the **Users** page): that ends their sessions
and revokes their keys in one step, and they cannot sign in again. Make that part of your leaver process.
SCIM is not supported.

## Shared providers and what they cost

A platform administrator publishes a shared provider (`POST /v1/shared-providers`, or
`ragcentre provider add -f FILE --shared --enable-for TEAM`, or the **Shared providers** admin page) and
enables it for particular teams (`PUT /v1/providers/{id}/teams/{team_id}`; `DELETE` revokes). Teams use an
enabled provider in their pipelines but never read it:

- A team sees only the provider's name, kind, type, model and dimensions, and the interface reads "Managed by
  your platform administrator". Endpoint, configuration, secrets and environment-variable names are never
  sent to team callers, and a team cannot change a shared provider.
- A team's connection test returns pass or fail and one of `unreachable`, `rejected_credentials` or `other`,
  never upstream text.
- Revoking a team's access takes effect before the next piece of work and before any cached result is used.
- A provider is bounded by the corpus's team, not by the caller, so a platform administrator's request for a
  team's corpus uses that team's providers.
- Types that open their own connections through a database client (Qdrant, pgvector, Chroma server or cloud,
  LanceDB, Redis, Weaviate, Elasticsearch, OpenSearch, Milvus, Pinecone, MongoDB) can only be shared
  providers, because RAGCentre cannot check their destinations at connect time. Treat them as
  administrator-trusted configuration.

**There is no deduplication across teams.** Nodes and caches are keyed by the owning team: parse results,
embeddings, language-model answers and query transforms. Two teams that index the same text on one shared
embedder embed it twice and are charged twice, in time and in provider tokens. This is deliberate: it is what
stops one team's text reaching another team's endpoint or cache, and what keeps a team from learning, through
a cache hit or a statistic, that another team has processed the same bytes. Uploaded original files are
still stored once, by content hash. Budget for the extra cost when several teams will index the same
material.

## API keys

Every key belongs to one team and one creator and expires. Signed-in members create keys with
`POST /v1/keys` (header `X-RAGCentre-Team-ID`, body `{"name": "search-mcp", "scope": "read"}`), from the
**Keys** page, or from the server's shell:

```sh
ragcentre account create-key --creator ana --team search --scope read --expires-at 2027-06-01T00:00:00Z
```

- **Scope.** `read` reads and queries. `full` also changes corpora, documents, pipelines and evaluations.
  Viewers can create `read` keys; editors and owners can create either.
- **Capped by the creator.** A key can do what its scope allows *and* what its creator can do in that team
  right now, evaluated on every request. Demote the creator and their keys lose power at once.
- **No administration.** Keys never manage providers, members or keys, whatever their scope. Automation
  that must change those needs a person's session.
- **Expiry.** `expires_at` (ISO 8601 with a timezone) defaults to 90 days and may not be more than 365 days
  away. Expired, revoked and unknown keys all answer the same 401 ("This key is unknown or was revoked.").
- **Revocation.** A key is revoked when its creator is disabled, removed from the team, or loses the
  provider group that gave them the team. Teams that need durable automation should have it created by an
  owner who stays.
- **Visibility.** Members list and revoke their own keys (`GET /v1/keys`, `DELETE /v1/keys/{id}`). Owners and
  platform administrators see and revoke every key of the team. Lists show team, scope, creator and expiry,
  never the secret, which is shown once at creation.

Clients read the key from `RAGCENTRE_API_KEY`. The MCP server needs a `read` key. `ragcentre whoami` and
`GET /v1/auth/whoami` report a key's team, scope, expiry and current role cap.

## Egress policy

Providers a team owns, and the identity provider, are reached through RAGCentre's own HTTP client. It
resolves the name and checks the address immediately before connecting, does not follow redirects and
ignores environment proxies. By default it refuses loopback, private (RFC 1918), carrier-grade NAT, link-local,
unique-local and cloud metadata addresses.

To let teams reach an internal service, a platform administrator lists it in `RAGCENTRE_EGRESS_ALLOW`
(comma-separated hostnames, addresses or CIDRs). Two consequences:

- A **non-empty** allowlist restricts public destinations as well: only listed hosts and addresses are
  reachable. Link-local and metadata addresses stay blocked regardless.
- It applies to everyone, team-owned and shared providers alike. A team that points a provider at an
  unlisted internal address is refused with a message telling it to ask a platform administrator.

Team-owned `sqlite_vec` and local Chroma stores get a path under `<data dir>/stores/<team id>/<name>`; a
path supplied by the team is refused. Database-client store types cannot be team-owned (see above). OCR
services make their own upstream connections and need network controls of their own.

## Ingest concurrency and token budgets

Workers claim work one team at a time, the team served least recently first, so one team's large upload does
not delay another team's documents.

- **Ingest concurrency.** `RAGCENTRE_TEAM_INGEST_CONCURRENCY` is the most node runs one team may have running
  at once (unset: no cap). A platform administrator can set another cap for one team, or pause it with 0:
  `ragcentre team limits TEAM --ingest-concurrency N` (`--default` goes back to the deployment default) or
  `PUT /v1/teams/{id}/limits`. Pausing one team blocks nobody else.
- **Daily token budget.** A platform administrator can limit the tokens a team spends per UTC day on one
  shared provider: `ragcentre team budget TEAM PROVIDER --daily-tokens N` (`--unlimited` lifts it) or
  `PUT /v1/teams/{id}/provider-budgets/{provider_id}`. Every language-model and embedding call is charged to
  the team that owns the corpus, including calls with no cross-team cache hit to hide. A run that would pass
  the budget stops with `llm_budget_exceeded`, naming only that team's own spend. Where a provider reports no
  token counts, RAGCentre estimates them from text length.
- **Usage.** Owners read their team's usage, limits, budgets and queue at `GET /v1/teams/{id}/usage`.

## Original files

Anyone who can read a corpus can download the original uploaded files, viewers included:
`GET /v1/documents/{id}/content`. That is the only route to the stored bytes. Do not give someone
viewer access to a corpus if they should not be able to copy its source files.

## What access control does not cover

Permissions are per team, not per document or per corpus.

- Everyone in a team with read access reads **every** corpus and document of that team. There are no
  per-document or per-corpus permissions inside a team, and a read key sees everything its team's viewers can.
  Put material with different audiences in different teams.
- A corpus belongs to exactly one team. There is no sharing of a corpus, document or pipeline between
  teams, and no grants.
- Platform administrators can read every team's data and are not limited by roles. Treat the role as a
  trusted one, and see [Audit log](#audit-log).
- Data connectors are not part of this release.
- Team separation is enforced by the application on a single SQLite database and one data directory. It is
  not separate encryption or separate storage per team: anyone with the data directory or the database file
  has every team's data.

## Audit log

Owners read their team's log at `GET /v1/teams/{id}/audit` (or the **Audit** page), newest first, filtered by
`action`, `actor_id`, `actor_kind`, `since` and `until`. Platform administrators read everything, including
events that belong to no team, at `GET /v1/audit`.

It records sign-ins and failed sign-ins, sign-out, password changes, users, setup links and membership
changes, key creation and revocation, provider, secret and shared-provider changes, corpus and document
deletions, pipeline creation and archiving, evaluation dataset deletions and runs, manual retries, team limits and budgets,
maintenance, and authenticated calls that authorization refused. It never records a password, key,
provider secret, query or document text. Refused calls are recorded at most `RAGCENTRE_AUDIT_DENIED_PER_MINUTE`
(30) times a minute per caller.

**Queries are counted, not logged:** `GET /v1/teams/{id}/query-counts` gives per-hour counts by team and kind of
caller (session or key).

Rows older than `RAGCENTRE_AUDIT_RETENTION_DAYS` (180) and counts older than
`RAGCENTRE_AUDIT_COUNTER_RETENTION_DAYS` (365) are purged at startup, hourly while a worker is idle, and by
`POST /v1/admin/gc`. If the tables pass `RAGCENTRE_AUDIT_MAX_MB` (1024) the oldest rows go first. Export the
log elsewhere if you need to keep it longer.

## Retiring teams and people

- **Archive a team** with `PATCH /v1/teams/{id}` and `{"status": "archived"}`. Teams that own data are never
  deleted. Every call into an archived team, from members, keys and platform administrators alike, answers
  `403 team_archived` until the team is made `active` again. There is no read-only browsing. Sign-in to other
  teams is unaffected.
- **Disable a user** with `PATCH /v1/users/{id}` and `{"status": "disabled"}`: their sessions and keys end at
  once and they cannot sign in. Enabling them again restores sign-in, not their keys.
- **Remove a member** with `DELETE /v1/teams/{id}/members/{username}`: their access to the team ends on their
  next call and the keys they made for it are revoked.

## Limits

- Single sign-on has been tried against one open-source provider. Vendors differ in how they send groups,
  especially for people in many; check yours with a test account before relying on group mapping.
- Everything runs on SQLite with one writer. It has not been load tested with large numbers of concurrent
  members.
- Behind an HTTPS proxy the session cookie, trusted-proxy addresses and egress checks are as described above.
  Try your own proxy setup with a test account before opening the service to everyone.
- Provider connections of database-client store types are not constrained by RAGCentre's egress checks; use
  network controls if their reconnects or discovered endpoints must be limited.
