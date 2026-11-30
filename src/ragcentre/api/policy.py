"""The route policy table: what every route requires of its caller.

One entry per (method, route template). The request guard reads it to decide which routes are public
and which a read-scoped key may reach, and :mod:`ragcentre.api.authz` reads the capability each route
needs. A route that is not public needs a capability or must be listed in ``ANY_AUTHENTICATED``, so a
route added without one fails when this module loads. ``ids`` lists the path, query, header and body fields a route
resolves to a stored resource or team. Each is passed to :mod:`ragcentre.api.authz` by the handler, and a
test fails when one is missing. A name that only has meaning inside an already authorized resource (a
pipeline's ``node_id``) is listed too and is covered by authorizing that pipeline.
A route the table does not list is never public and never reachable with a read key.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Final, Literal

from ragcentre.api.capabilities import Capability
from ragcentre.api.ui import is_api_path


class Policy(Enum):
    PUBLIC = "public"  # no credential
    SESSION_ONLY = "session_only"  # a browser session; the handler rejects bearer credentials
    READ = "read"  # any credential, a read-scoped key included
    FULL = "full"  # any credential except a read-scoped key
    ADMIN = "admin"  # platform administrators only; the route's capability is one only they hold


@dataclass(frozen=True, slots=True)
class IdRef:
    source: Literal["path", "query", "body", "header"]
    name: str


@dataclass(frozen=True, slots=True)
class RoutePolicy:
    method: str
    template: str
    policy: Policy
    capability: Capability | None = None
    ids: tuple[IdRef, ...] = ()
    action: str | None = None  # what a role without the capability cannot do, for the error sentence


WEBSOCKET: Final = "WEBSOCKET"
# The built web UI is mounted at the root; these are the only routes outside /v1.
UI_TEMPLATE: Final = "/{path:path}"


def _path(name: str) -> IdRef:
    return IdRef("path", name)


def _query(name: str) -> IdRef:
    return IdRef("query", name)


def _body(name: str) -> IdRef:
    return IdRef("body", name)


def _header(name: str) -> IdRef:
    return IdRef("header", name)


def _r(
    method: str, template: str, policy: Policy, capability: Capability | None, *ids: IdRef, action: str | None = None
) -> RoutePolicy:
    return RoutePolicy(method, template, policy, capability, ids, action)


_PUBLIC, _SESSION, _READ, _FULL, _ADMIN = Policy.PUBLIC, Policy.SESSION_ONLY, Policy.READ, Policy.FULL, Policy.ADMIN
_CORPUS, _DOCUMENT, _PIPELINE, _PROVIDER = (
    _path("corpus_id"),
    _path("document_id"),
    _path("pipeline_id"),
    _path("provider_id"),
)
_DATASET, _RUN = _path("dataset_id"), _path("run_id")
_TEAM = _header("X-RAGCentre-Team-ID")
_READ_CORPUS, _WRITE_CORPUS, _QUERY = Capability.CORPUS_READ, Capability.CORPUS_WRITE, Capability.QUERY
_PROVIDERS, _KEYS = Capability.PROVIDERS_MANAGE, Capability.KEYS_OWN
_TEAMS, _SYSTEM, _AUDIT = Capability.TEAMS_MANAGE, Capability.SYSTEM_ADMIN, Capability.AUDIT_READ
_USERS, _MEMBERS = Capability.USERS_MANAGE, Capability.MEMBERS_MANAGE
_QUOTAS, _USAGE = Capability.QUOTAS_MANAGE, Capability.USAGE_READ

# Routes any authenticated caller may use, so they need no capability: the account's own session routes,
# the provider type catalog, and the API documents.
ANY_AUTHENTICATED: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("POST", "/v1/auth/logout"),
        ("POST", "/v1/auth/password"),
        ("GET", "/v1/auth/me"),
        ("GET", "/v1/auth/csrf"),
        ("GET", "/v1/provider-types"),
        *(
            (method, path)
            for method in ("GET", "HEAD")
            for path in ("/v1/docs", "/v1/docs/oauth2-redirect", "/v1/openapi.json")
        ),
    }
)

ROUTES: Final[tuple[RoutePolicy, ...]] = (
    # Built UI (GET and HEAD) and the credential-free API routes.
    _r("GET", UI_TEMPLATE, _PUBLIC, None),
    _r("HEAD", UI_TEMPLATE, _PUBLIC, None),
    _r("GET", "/v1/health", _PUBLIC, None),
    _r("GET", "/v1/auth/config", _PUBLIC, None),
    _r("GET", "/v1/auth/whoami", _PUBLIC, None),
    _r("POST", "/v1/auth/setup", _PUBLIC, None),
    _r("POST", "/v1/auth/login", _PUBLIC, None),
    _r("GET", "/v1/auth/oidc/start", _PUBLIC, None),
    _r("GET", "/v1/auth/oidc/callback", _PUBLIC, None),
    _r("GET", "/v1/auth/setup-link/{token}", _PUBLIC, None),
    _r("POST", "/v1/auth/setup-link/{token}", _PUBLIC, None),
    # OpenAPI documents need a credential but never a read-scoped one.
    *(
        _r(method, path, _FULL, None)
        for method in ("GET", "HEAD")
        for path in ("/v1/docs", "/v1/docs/oauth2-redirect", "/v1/openapi.json")
    ),
    # Browser-session credentials.
    _r("POST", "/v1/auth/logout", _SESSION, None),
    _r("POST", "/v1/auth/password", _SESSION, None),
    _r("GET", "/v1/auth/me", _SESSION, None),
    _r("GET", "/v1/auth/csrf", _SESSION, None),
    _r("GET", "/v1/keys", _SESSION, _KEYS, _TEAM),
    _r("POST", "/v1/keys", _SESSION, _KEYS, _TEAM),
    _r("DELETE", "/v1/keys/{key_id}", _SESSION, _KEYS, _path("key_id")),
    # Corpora, documents, pipeline status and query: reachable with a read-scoped key.
    _r("GET", "/v1/corpora", _READ, _READ_CORPUS, _TEAM),
    _r("GET", "/v1/corpora/{corpus_id}", _READ, _READ_CORPUS, _CORPUS),
    _r("GET", "/v1/corpora/{corpus_id}/documents", _READ, _READ_CORPUS, _CORPUS, _query("pipeline_id")),
    _r("GET", "/v1/corpora/{corpus_id}/pipelines", _READ, _READ_CORPUS, _CORPUS),
    _r("GET", "/v1/documents/{document_id}", _READ, _READ_CORPUS, _DOCUMENT),
    _r(
        "GET",
        "/v1/documents/{document_id}/chunks",
        _READ,
        _READ_CORPUS,
        _DOCUMENT,
        _query("pipeline_id"),
        _query("node_id"),
    ),
    _r("GET", "/v1/documents/{document_id}/content", _READ, _READ_CORPUS, _DOCUMENT),
    _r("GET", "/v1/documents/{document_id}/parsed", _READ, _READ_CORPUS, _DOCUMENT, _query("pipeline_id")),
    _r("GET", "/v1/documents/{document_id}/outline", _READ, _READ_CORPUS, _DOCUMENT, _query("pipeline_id")),
    _r("GET", "/v1/chunks/{chunk_id}", _READ, _READ_CORPUS, _path("chunk_id")),
    _r("GET", "/v1/pipelines/{pipeline_id}/status", _READ, _READ_CORPUS, _PIPELINE),
    _r("POST", "/v1/corpora/{corpus_id}/query", _READ, _QUERY, _CORPUS, _body("pipeline_id")),
    # Everything else needs a full-scope credential.
    _r("POST", "/v1/admin/gc", _ADMIN, _SYSTEM),
    _r("POST", "/v1/admin/cache/clear", _ADMIN, _SYSTEM),
    _r("GET", "/v1/teams", _READ, _READ_CORPUS),
    _r("POST", "/v1/teams", _ADMIN, _TEAMS),
    _r("GET", "/v1/teams/{team_id}", _ADMIN, _TEAMS, _path("team_id")),
    _r("PATCH", "/v1/teams/{team_id}", _ADMIN, _TEAMS, _path("team_id")),
    _r("GET", "/v1/teams/{team_id}/audit", _FULL, _AUDIT, _path("team_id")),
    _r("GET", "/v1/teams/{team_id}/query-counts", _FULL, _AUDIT, _path("team_id")),
    _r("GET", "/v1/teams/{team_id}/usage", _FULL, _USAGE, _path("team_id")),
    _r("GET", "/v1/teams/{team_id}/limits", _ADMIN, _QUOTAS, _path("team_id")),
    _r("PUT", "/v1/teams/{team_id}/limits", _ADMIN, _QUOTAS, _path("team_id")),
    _r("GET", "/v1/teams/{team_id}/provider-budgets/{provider_id}", _ADMIN, _QUOTAS, _path("team_id"), _PROVIDER),
    _r("PUT", "/v1/teams/{team_id}/provider-budgets/{provider_id}", _ADMIN, _QUOTAS, _path("team_id"), _PROVIDER),
    _r("GET", "/v1/teams/{team_id}/members", _FULL, _MEMBERS, _path("team_id")),
    _r("GET", "/v1/teams/{team_id}/member-candidates", _FULL, _MEMBERS, _path("team_id")),
    _r("PUT", "/v1/teams/{team_id}/members/{username}", _FULL, _MEMBERS, _path("team_id"), _path("username")),
    _r("DELETE", "/v1/teams/{team_id}/members/{username}", _FULL, _MEMBERS, _path("team_id"), _path("username")),
    _r("GET", "/v1/users", _ADMIN, _USERS),
    _r("POST", "/v1/users", _ADMIN, _USERS, _body("team_id")),
    _r("GET", "/v1/users/{user_id}", _ADMIN, _USERS, _path("user_id")),
    _r("PATCH", "/v1/users/{user_id}", _ADMIN, _USERS, _path("user_id")),
    _r("GET", "/v1/users/{user_id}/keys", _ADMIN, _USERS, _path("user_id")),
    _r("POST", "/v1/users/{user_id}/setup-link", _ADMIN, _USERS, _path("user_id"), _body("team_id")),
    _r("GET", "/v1/audit", _ADMIN, _SYSTEM),
    _r("GET", "/v1/ocr-services", _ADMIN, _SYSTEM),
    _r("POST", "/v1/ocr-services/scan", _ADMIN, _SYSTEM),
    _r("GET", "/v1/provider-types", _READ, None),
    _r("GET", "/v1/providers", _FULL, Capability.PROVIDERS_READ, _TEAM),
    _r("GET", "/v1/shared-providers", _ADMIN, Capability.SHARED_PROVIDERS_MANAGE),
    _r("POST", "/v1/shared-providers", _ADMIN, Capability.SHARED_PROVIDERS_MANAGE),
    _r(
        "PUT",
        "/v1/providers/{provider_id}/teams/{team_id}",
        _ADMIN,
        Capability.SHARED_PROVIDERS_MANAGE,
        _PROVIDER,
        _path("team_id"),
    ),
    _r(
        "DELETE",
        "/v1/providers/{provider_id}/teams/{team_id}",
        _ADMIN,
        Capability.SHARED_PROVIDERS_MANAGE,
        _PROVIDER,
        _path("team_id"),
    ),
    _r("POST", "/v1/providers", _FULL, _PROVIDERS, _TEAM),
    _r("GET", "/v1/providers/{provider_id}", _FULL, Capability.PROVIDERS_READ, _PROVIDER),
    _r("PATCH", "/v1/providers/{provider_id}", _FULL, _PROVIDERS, _PROVIDER),
    _r("DELETE", "/v1/providers/{provider_id}", _FULL, _PROVIDERS, _PROVIDER),
    _r("POST", "/v1/providers/{provider_id}/test", _FULL, _PROVIDERS, _PROVIDER),
    _r("PUT", "/v1/providers/{provider_id}/secrets/{key}", _FULL, _PROVIDERS, _PROVIDER),
    _r("DELETE", "/v1/providers/{provider_id}/secrets/{key}", _FULL, _PROVIDERS, _PROVIDER),
    _r("POST", "/v1/providers/{provider_id}/ocr-check", _ADMIN, _SYSTEM, _PROVIDER),
    _r("POST", "/v1/corpora", _FULL, _WRITE_CORPUS, _TEAM, _body("team_id"), action="create corpora"),
    _r("PATCH", "/v1/corpora/{corpus_id}", _FULL, _WRITE_CORPUS, _CORPUS),
    _r("PATCH", "/v1/corpora/{corpus_id}/metadata-schema", _FULL, _WRITE_CORPUS, _CORPUS),
    _r("PUT", "/v1/corpora/{corpus_id}/active-pipeline", _FULL, _WRITE_CORPUS, _CORPUS, _body("pipeline_id")),
    _r("POST", "/v1/corpora/{corpus_id}/pipelines", _FULL, _WRITE_CORPUS, _CORPUS, _body("nodes[].provider")),
    _r("GET", "/v1/pipelines/{pipeline_id}", _FULL, _READ_CORPUS, _PIPELINE),
    _r("GET", "/v1/pipelines/{pipeline_id}/diff", _FULL, _READ_CORPUS, _PIPELINE, _query("against")),
    _r("POST", "/v1/pipelines/{pipeline_id}/retry-failed", _FULL, _WRITE_CORPUS, _PIPELINE),
    _r("POST", "/v1/pipelines/{pipeline_id}/archive", _FULL, _WRITE_CORPUS, _PIPELINE),
    _r("POST", "/v1/corpora/{corpus_id}/documents", _FULL, _WRITE_CORPUS, _CORPUS, action="upload documents"),
    _r("PATCH", "/v1/documents/{document_id}", _FULL, _WRITE_CORPUS, _DOCUMENT, action="edit documents"),
    _r("DELETE", "/v1/documents/{document_id}", _FULL, _WRITE_CORPUS, _DOCUMENT, action="delete documents"),
    _r("PUT", "/v1/documents/{document_id}/content", _FULL, _WRITE_CORPUS, _DOCUMENT, action="replace documents"),
    _r(
        "GET",
        "/v1/node-runs",
        _FULL,
        _READ_CORPUS,
        _query("corpus_id"),
        _query("document_id"),
        _query("pipeline_id"),
    ),
    _r("POST", "/v1/node-runs/{run_id}/retry", _FULL, _WRITE_CORPUS, _RUN),
    _r("POST", "/v1/corpora/{corpus_id}/eval/datasets", _FULL, _WRITE_CORPUS, _CORPUS),
    _r("GET", "/v1/corpora/{corpus_id}/eval/datasets", _FULL, _READ_CORPUS, _CORPUS),
    _r("GET", "/v1/eval/datasets/{dataset_id}", _FULL, _READ_CORPUS, _DATASET),
    _r("DELETE", "/v1/eval/datasets/{dataset_id}", _FULL, _WRITE_CORPUS, _DATASET),
    _r("GET", "/v1/eval/datasets/{dataset_id}/items", _FULL, _READ_CORPUS, _DATASET),
    _r("GET", "/v1/corpora/{corpus_id}/eval/runs", _FULL, _READ_CORPUS, _CORPUS),
    _r("POST", "/v1/eval/runs", _FULL, _WRITE_CORPUS, _body("dataset_id"), _body("pipeline_ids")),
    _r("GET", "/v1/eval/runs/{run_id}", _FULL, _READ_CORPUS, _RUN),
    _r("GET", "/v1/eval/runs/{run_id}/items", _FULL, _READ_CORPUS, _RUN, _query("a"), _query("b")),
)


def _compile(template: str) -> re.Pattern[str]:
    """``{name}`` matches one path segment and ``{name:path}`` the rest of the path, as in Starlette."""
    pattern, end = "", 0
    for param in re.finditer(r"\{\w+(:path)?\}", template):
        pattern += re.escape(template[end : param.start()]) + (".*" if param.group(1) else "[^/]+")
        end = param.end()
    return re.compile(pattern + re.escape(template[end:]), re.DOTALL)


class PolicyTable:
    """Entries indexed for lookup by the concrete (method, path) the guard sees before routing."""

    def __init__(self, routes: Iterable[RoutePolicy]) -> None:
        self.routes: tuple[RoutePolicy, ...] = tuple(routes)
        keys = [(r.method, r.template) for r in self.routes]
        if len(set(keys)) != len(keys):
            raise ValueError("the route policy table lists a (method, template) twice")
        for route in self.routes:
            if (
                route.method != WEBSOCKET
                and route.capability is None
                and route.policy is not Policy.PUBLIC
                and (route.method, route.template) not in ANY_AUTHENTICATED
            ):
                raise ValueError(f"{route.method} {route.template} needs a capability in the route policy table")
        self._compiled = [(r, _compile(r.template)) for r in self.routes]

    def lookup(self, method: str, path: str) -> RoutePolicy | None:
        """The entry for a concrete request. API paths and UI paths never match each other's entries."""
        api = is_api_path(path)
        for route, pattern in self._compiled:
            if route.method == method and is_api_path(route.template) == api and pattern.fullmatch(path):
                return route
        return None


POLICY: Final = PolicyTable(ROUTES)
