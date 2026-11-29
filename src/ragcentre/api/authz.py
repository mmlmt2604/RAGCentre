"""Team ownership of stored resources: which team a resource belongs to, and who may reach it.

Every corpus-scoped id a route loads (from the path, query or body) goes through one of the
``require_*`` functions first. Each resolves the id up to its corpus, then decides in this order:

1. The id is missing, or the caller is not a member of its team: ``NotFound`` with the route's own
   wording. The two cases are indistinguishable by design, so a caller learns nothing about another
   team's resources.
2. A second id in the same request resolves to a different team than the first: also ``NotFound``. One
   request acts in one team, even for a caller who belongs to both.
3. The team is archived: ``TeamArchived``.
4. The caller's role (or key scope) lacks the capability the route's policy entry names: ``Forbidden``.

Roles are read from the database once per request (the guard looks them up while resolving the
principal) and never cached beyond it, so a removal or a demotion applies on the next call.
Platform administrators hold every capability in every team. A request with no credential reaches a
handler only while no account exists (first-run); it then acts as an administrator.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final, Literal

from ragcentre.api.capabilities import (
    KEY_CAPABILITIES,
    PLATFORM_ADMIN,
    PLATFORM_ONLY,
    ROLE_CAPABILITIES,
    Capability,
)
from ragcentre.api.policy import RoutePolicy
from ragcentre.api.principal import Principal
from ragcentre.context import AppContext
from ragcentre.errors import Forbidden, NotFound, TeamArchived, TeamConflict, TeamRequired
from ragcentre.teams import find_team, list_teams, memberships_of

TEAM_HEADER: Final = "X-RAGCentre-Team-ID"
RunKind = Literal["node", "eval"]

_WHO: Final = {
    Capability.CORPUS_READ: "Viewers, editors and owners",
    Capability.QUERY: "Viewers, editors and owners",
    Capability.CORPUS_WRITE: "Editors and owners",
}
_DEFAULT_ACTIONS: Final = {
    Capability.CORPUS_READ: "read this team's data",
    Capability.QUERY: "query this team's corpora",
    Capability.CORPUS_WRITE: "change corpora, documents, pipelines and evaluations",
    Capability.PROVIDERS_MANAGE: "manage providers",
    Capability.MEMBERS_MANAGE: "manage members",
    Capability.KEYS_MANAGE: "manage API keys",
    Capability.AUDIT_READ: "read the audit log",
    Capability.TEAMS_MANAGE: "manage teams",
    Capability.SHARED_PROVIDERS_MANAGE: "manage shared providers",
    Capability.SYSTEM_ADMIN: "run system maintenance",
    Capability.USERS_MANAGE: "manage users",
}


@dataclass(frozen=True, slots=True)
class Access:
    """What a principal may do in one team."""

    team_id: str
    slug: str
    status: str
    role: str | None  # a session's role; ``None`` for keys, administrators and first-run access
    capabilities: frozenset[Capability]


def _deny(principal: Principal, team_id: str | None) -> None:
    """Note that this request is about to be refused, and which team the refused resource belongs to
    (``None`` when it resolves to none). The error handler records it after the response is built."""
    principal.request_cache["denied_team"] = team_id


def _route(principal: Principal) -> RoutePolicy | None:
    route: RoutePolicy | None = principal.request_cache.get("route")
    return route


def _article(role: str) -> str:
    return f"an {role}" if role[0] in "aeiou" else f"a {role}"


def _who_can(capability: Capability) -> str:
    return _WHO.get(capability, "Platform administrators" if capability in PLATFORM_ONLY else "Owners")


def forbidden(
    access: Access | None, capability: Capability, principal: Principal, action: str | None = None
) -> Forbidden:
    """The 403 for a caller who lacks ``capability``: the cause, and who can do it."""
    action = action or _DEFAULT_ACTIONS[capability]
    if capability in PLATFORM_ONLY:
        return Forbidden(f"Only platform administrators can {action}.")
    if principal.kind == "key":
        return Forbidden(f"This key cannot {action}. {_who_can(capability)} can, signed in with a browser session.")
    who = _who_can(capability)
    if access is not None and access.role is not None:
        return Forbidden(f"You are {_article(access.role)} in team {access.slug}. {who} can {action}.")
    return Forbidden(f"{who} can {action}.")


def _is_open(ctx: AppContext, principal: Principal) -> bool:
    """First-run access: no credential, and no account exists yet (so nothing is protected)."""
    if principal.kind != "none":
        return False
    cache = principal.request_cache
    if "open" not in cache:
        cache["open"] = not ctx.accounts.has_accounts()
    return bool(cache["open"])


def _memberships(ctx: AppContext, principal: Principal) -> dict[str, dict[str, Any]]:
    cache = principal.request_cache
    if "memberships" not in cache:
        assert principal.user_id is not None
        cache["memberships"] = {} if principal.platform_admin else memberships_of(ctx.db, principal.user_id)
    result: dict[str, dict[str, Any]] = cache["memberships"]
    return result


def _team_row(ctx: AppContext, principal: Principal, team_id: str) -> dict[str, Any] | None:
    teams: dict[str, dict[str, Any] | None] = principal.request_cache.setdefault("teams", {})
    if team_id not in teams:
        row = ctx.db.one("SELECT * FROM teams WHERE id = ?", (team_id,))
        teams[team_id] = dict(row) if row is not None else None
    return teams[team_id]


def access_in(ctx: AppContext, principal: Principal, team_id: str) -> Access | None:
    """The principal's access to a team, or ``None`` when it has none (a caller outside the team)."""
    if principal.kind == "session" and not principal.platform_admin:
        member = _memberships(ctx, principal).get(team_id)
        if member is None:
            return None
        return Access(team_id, member["team_slug"], member["status"], member["role"], ROLE_CAPABILITIES[member["role"]])
    if principal.kind == "key":
        role = principal.request_cache["key"]["role_cap"]
        cap = PLATFORM_ADMIN if role == "platform_admin" else ROLE_CAPABILITIES[role]
        capabilities = KEY_CAPABILITIES[principal.scope] & cap if team_id == principal.team_id else None
    else:  # an administrator, or first-run access
        capabilities = PLATFORM_ADMIN if principal.platform_admin or _is_open(ctx, principal) else None
    team = _team_row(ctx, principal, team_id) if capabilities is not None else None
    if team is None or capabilities is None:
        return None
    return Access(team_id, team["slug"], team["status"], None, capabilities)


def authorize(
    principal: Principal, access: Access, capability: Capability | None = None, action: str | None = None
) -> None:
    """Refuse an archived team, then a capability the caller lacks. ``capability`` defaults to the route's."""
    route = _route(principal)
    if capability is None and route is not None:
        capability = route.capability
        action = action or route.action
    if access.status == "archived":
        _deny(principal, access.team_id)
        raise TeamArchived(f"Team {access.slug} is archived. A platform administrator can unarchive it.")
    if capability is not None and capability not in access.capabilities:
        _deny(principal, access.team_id)
        raise forbidden(access, capability, principal, action)


def teams_with(ctx: AppContext, principal: Principal, capability: Capability) -> list[str] | None:
    """Ids of the active teams where the principal holds ``capability``; ``None`` means every team."""
    if principal.kind == "session" and not principal.platform_admin:
        return [
            team_id
            for team_id, m in _memberships(ctx, principal).items()
            if m["status"] == "active" and capability in ROLE_CAPABILITIES[m["role"]]
        ]
    if principal.kind == "key":
        access = access_in(ctx, principal, principal.team_id) if principal.team_id is not None else None
        return [access.team_id] if access and access.status == "active" and capability in access.capabilities else []
    return None if principal.platform_admin or _is_open(ctx, principal) else []


def _team_of(ctx: AppContext, sql: str, ref: object) -> str | None:
    team_id = ctx.db.scalar(sql, (ref,))
    return None if team_id is None else str(team_id)


def team_of_corpus(ctx: AppContext, corpus_id: str) -> str | None:
    return _team_of(ctx, "SELECT team_id FROM corpora WHERE id = ?", corpus_id)


def team_of_document(ctx: AppContext, document_id: str) -> str | None:
    return _team_of(
        ctx,
        "SELECT c.team_id FROM documents d JOIN corpora c ON c.id = d.corpus_id WHERE d.id = ?",
        document_id,
    )


def team_of_pipeline(ctx: AppContext, pipeline_id: str) -> str | None:
    return _team_of(
        ctx,
        "SELECT c.team_id FROM pipelines p JOIN corpora c ON c.id = p.corpus_id WHERE p.id = ?",
        pipeline_id,
    )


def team_of_dataset(ctx: AppContext, dataset_id: str) -> str | None:
    return _team_of(
        ctx,
        "SELECT c.team_id FROM eval_datasets d JOIN corpora c ON c.id = d.corpus_id WHERE d.id = ?",
        dataset_id,
    )


def team_of_run(ctx: AppContext, run_id: str | int, kind: RunKind = "node") -> str | None:
    """The team of a node run (an integer id) or of an evaluation run."""
    if kind == "node":
        return _team_of(
            ctx,
            "SELECT c.team_id FROM node_runs r JOIN corpora c ON c.id = r.corpus_id WHERE r.id = ?",
            run_id,
        )
    return _team_of(
        ctx,
        "SELECT c.team_id FROM eval_runs r JOIN eval_datasets d ON d.id = r.dataset_id "
        "JOIN corpora c ON c.id = d.corpus_id WHERE r.id = ?",
        run_id,
    )


def team_of_provider(ctx: AppContext, provider_id: str) -> str | None:
    """The team that owns a provider, or ``None`` for a platform-owned one (or a missing one)."""
    return _team_of(ctx, "SELECT team_id FROM providers WHERE id = ?", provider_id)


def team_of_chunk(ctx: AppContext, chunk_id: str) -> str | None:
    return _team_of(
        ctx,
        "SELECT c.team_id FROM chunks k JOIN documents d ON d.id = k.document_id "
        "JOIN corpora c ON c.id = d.corpus_id WHERE k.id = ?",
        chunk_id,
    )


def _require(ctx: AppContext, principal: Principal, team_id: str | None, message: str) -> str:
    if team_id is None:
        raise NotFound(message)
    access = access_in(ctx, principal, team_id)
    if access is None:
        _deny(principal, team_id)
        raise NotFound(message)
    cache = principal.request_cache
    bound = cache.get("team_id")
    if bound is not None and bound != team_id:
        _deny(principal, team_id)
        raise NotFound(message)
    authorize(principal, access)
    cache["team_id"] = team_id
    return team_id


def require_team(ctx: AppContext, principal: Principal, team_id: str, *, message: str | None = None) -> str:
    """The team id of a route that names a team in its path, or ``NotFound`` when the team does not exist or the
    caller has no access to it (the same answer for both)."""
    exists = ctx.db.scalar("SELECT 1 FROM teams WHERE id = ?", (team_id,)) is not None
    return _require(ctx, principal, team_id if exists else None, message or f"Team {team_id} was not found.")


def require_corpus(ctx: AppContext, principal: Principal, corpus_id: str, *, message: str | None = None) -> str:
    """The corpus's team id, or ``NotFound`` (with ``message``) when the corpus is missing or out of reach."""
    return _require(ctx, principal, team_of_corpus(ctx, corpus_id), message or f"Corpus {corpus_id} was not found.")


def require_document(ctx: AppContext, principal: Principal, document_id: str, *, message: str | None = None) -> str:
    return _require(
        ctx, principal, team_of_document(ctx, document_id), message or f"Document {document_id} was not found."
    )


def require_pipeline(ctx: AppContext, principal: Principal, pipeline_id: str, *, message: str | None = None) -> str:
    return _require(
        ctx, principal, team_of_pipeline(ctx, pipeline_id), message or f"Pipeline {pipeline_id} was not found."
    )


def require_dataset(ctx: AppContext, principal: Principal, dataset_id: str, *, message: str | None = None) -> str:
    return _require(ctx, principal, team_of_dataset(ctx, dataset_id), message or f"Dataset {dataset_id} was not found.")


def require_run(
    ctx: AppContext,
    principal: Principal,
    run_id: str | int,
    *,
    kind: RunKind = "node",
    message: str | None = None,
) -> str:
    default = f"Node run {run_id} was not found." if kind == "node" else f"Evaluation run {run_id} was not found."
    return _require(ctx, principal, team_of_run(ctx, run_id, kind), message or default)


def require_chunk(ctx: AppContext, principal: Principal, chunk_id: str, *, message: str | None = None) -> str:
    return _require(ctx, principal, team_of_chunk(ctx, chunk_id), message or f"Chunk {chunk_id} was not found.")


def require_key(ctx: AppContext, principal: Principal, key_id: str) -> str | None:
    """The team of an API key the caller may manage, or ``None`` for a key tied to no team.

    Such a key (minted before keys had teams) is refused everywhere, so only an administrator may still
    reach it, to remove it. Anyone else gets the same ``NotFound`` as for a key that does not exist.
    """
    message = f"Key {key_id} was not found."
    key = ctx.accounts.get_key(key_id)
    if key is None:
        raise NotFound(message)
    if key["team_id"] is None:
        if not (principal.platform_admin or _is_open(ctx, principal)):
            _deny(principal, None)
            raise NotFound(message)
        return None
    return _require(ctx, principal, key["team_id"], message)


def require_provider(ctx: AppContext, principal: Principal, provider_id: str, *, message: str | None = None) -> None:
    """Providers are all platform-owned until teams own providers, so a team owner may read the built-in one
    and nothing else; administrators may do anything. Another provider is ``NotFound`` to a team owner.
    A provider that does belong to a team follows that team's rules."""
    from ragcentre.providers.manager import BUILTIN_PROVIDERS

    message = message or f"Provider {provider_id} was not found."
    row = ctx.db.one("SELECT team_id, name, kind, type FROM providers WHERE id = ?", (provider_id,))
    if row is None:
        raise NotFound(message)
    if row["team_id"] is not None:
        _require(ctx, principal, row["team_id"], message)
        return
    if principal.platform_admin or _is_open(ctx, principal):
        return
    route = _route(principal)
    capability = Capability.PROVIDERS_MANAGE
    if not teams_with(ctx, principal, capability):
        raise forbidden(None, capability, principal, route.action if route else None)
    if BUILTIN_PROVIDERS.get(row["name"]) != (row["kind"], row["type"]):
        _deny(principal, None)
        raise NotFound(message)
    if route is None or route.method != "GET":
        raise Forbidden("Built-in providers are managed by platform administrators.")


def _summary(team: dict[str, Any]) -> dict[str, str]:
    return {"id": team["id"], "slug": team["slug"], "name": team["name"]}


def _choose(ctx: AppContext, principal: Principal) -> TeamRequired | Forbidden:
    """The error for a collection route called without a team header."""
    if principal.platform_admin or principal.kind == "none":
        teams = list_teams(ctx.db)
    else:
        teams = [
            {"id": m["team_id"], "slug": m["team_slug"], "name": m["team_name"]}
            for m in _memberships(ctx, principal).values()
        ]
        if not teams:
            return Forbidden(
                "You are not a member of any team yet. Ask a team owner or a platform administrator to add you."
            )
    hint = f"Send the {TEAM_HEADER} header with a team id or slug (the CLI takes --team or RAGCENTRE_TEAM)."
    return TeamRequired(
        f"Choose a team. {hint}" if teams else "No team exists yet. Create one first (ragcentre team create).",
        details={"teams": [_summary(t) for t in teams]},
    )


def resolve_team(
    ctx: AppContext, principal: Principal, selector: str | None, *, allow_none: bool = False
) -> dict[str, Any] | None:
    """The team a collection route acts for, and a check that the caller may do what the route does there.

    A session always names the team in ``X-RAGCentre-Team-ID`` (an id or a slug), even with one team. A
    team the caller is not in, or that does not exist, is ``NotFound`` either way. A key is pinned to its
    team: the header may be left out or repeat it, and anything else is ``team_conflict`` whether it names
    a real team or not. First-run access (no account yet) may leave the header out while one team exists.
    """
    selector = (selector or "").strip()
    if principal.kind == "none":
        if not _is_open(ctx, principal):
            raise NotFound(f"Team {selector!r} was not found.")
        team = find_team(ctx.db, selector) if selector else None
        if selector and team is None:
            raise NotFound(f"Team {selector!r} was not found.")
        if team is None:
            teams = list_teams(ctx.db)
            if len(teams) == 1:
                team = teams[0]
            elif not teams and allow_none:
                return None
            else:
                raise _choose(ctx, principal)
    elif principal.kind == "key":
        assert principal.team_id is not None  # the guard refuses a key with no team
        team = _team_row(ctx, principal, principal.team_id)
        if team is None or (selector and selector not in (team["id"], team["slug"])):
            named = find_team(ctx.db, selector) if selector else None
            _deny(principal, named["id"] if named is not None else None)
            raise TeamConflict(
                f"This key belongs to one team. The {TEAM_HEADER} header names a different team, so leave it out."
            )
    else:
        if not selector:
            raise _choose(ctx, principal)
        team = find_team(ctx.db, selector)
        if team is None or access_in(ctx, principal, team["id"]) is None:
            _deny(principal, team["id"] if team is not None else None)
            raise NotFound(f"Team {selector!r} was not found.")
    access = access_in(ctx, principal, team["id"])
    if access is None:  # a key's own team vanished between the two reads
        _deny(principal, team["id"])
        raise NotFound(f"Team {selector!r} was not found.")
    authorize(principal, access)
    principal.request_cache["team_id"] = team["id"]
    return team
