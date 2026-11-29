"""Team endpoints, for platform administrators."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Response

from ragcentre import audit, quotas
from ragcentre.api import authz
from ragcentre.api.capabilities import Capability
from ragcentre.api.deps import get_ctx, get_principal
from ragcentre.api.pagination import PageParams, page_params
from ragcentre.api.principal import Principal
from ragcentre.audit import Action, Actor, KeyDetails, Target, TargetType
from ragcentre.context import AppContext
from ragcentre.errors import Conflict, NotFound, RateLimited, ValidationFailed
from ragcentre.models import api
from ragcentre.teams import (
    create_team,
    list_members,
    list_teams,
    member_candidates,
    remove_member,
    set_member_role,
    update_team,
)

router = APIRouter(tags=["teams"])


def _out(row: dict[str, Any]) -> api.Team:
    return api.Team.model_validate({**row, "external_allow_owner": bool(row["external_allow_owner"])})


def _not_found(team_id: str) -> NotFound:
    return NotFound(f"Team {team_id} was not found.")


@router.get("/teams", response_model=api.Page[api.Team])
def get_teams(
    params: PageParams = Depends(page_params),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Page[api.Team]:
    allowed = authz.teams_with(ctx, principal, Capability.CORPUS_READ)
    teams = [t for t in list_teams(ctx.db) if allowed is None or t["id"] in allowed]
    part, next_cursor = params.page(teams)
    return api.Page[api.Team](items=[_out(t) for t in part], next_cursor=next_cursor)


@router.post("/teams", response_model=api.Team, status_code=201)
def post_team(
    body: api.TeamCreate, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.Team:
    team = create_team(ctx.db, body.name, body.slug)
    audit.record(
        ctx, Actor.of(principal), Action.TEAM_CREATE, team_id=team["id"], target=Target(TargetType.TEAM, team["id"])
    )
    return _out(team)


@router.get("/teams/{team_id}", response_model=api.Team)
def get_team(team_id: str, ctx: AppContext = Depends(get_ctx)) -> api.Team:
    row = ctx.db.one("SELECT * FROM teams WHERE id = ?", (team_id,))
    if row is None:
        raise _not_found(team_id)
    return _out(dict(row))


@router.patch("/teams/{team_id}", response_model=api.Team)
def patch_team(
    team_id: str,
    body: api.TeamPatch,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Team:
    """Change a team's name, slug, status or external group mapping. Only the fields sent change."""
    before = ctx.db.scalar("SELECT status FROM teams WHERE id = ?", (team_id,))
    team = update_team(ctx.db, team_id, body.model_dump(exclude_unset=True))
    if team is None:
        raise _not_found(team_id)
    # One row per PATCH: a change of status is the event that matters, whatever else the request changed.
    action = Action.TEAM_UPDATE
    if before is not None and team["status"] != before:
        action = Action.TEAM_ARCHIVE if team["status"] == "archived" else Action.TEAM_UNARCHIVE
    audit.record(ctx, Actor.of(principal), action, team_id=team["id"], target=Target(TargetType.TEAM, team["id"]))
    return _out(team)


# ---- quotas -------------------------------------------------------------------------------------


def _limits(ctx: AppContext, team_id: str) -> dict[str, Any]:
    own = quotas.get_ingest_concurrency(ctx.db, team_id)
    default = ctx.settings.team_ingest_concurrency
    effective = default if own is None else own
    return {
        "ingest_concurrency": own,
        "effective_ingest_concurrency": effective,
        "paused": effective == 0,
    }


def _existing_team(ctx: AppContext, team_id: str) -> None:
    if ctx.db.scalar("SELECT 1 FROM teams WHERE id = ?", (team_id,)) is None:
        raise _not_found(team_id)


@router.get("/teams/{team_id}/limits", response_model=api.TeamLimits)
def get_team_limits(team_id: str, ctx: AppContext = Depends(get_ctx)) -> api.TeamLimits:
    """A team's ingest concurrency cap. Platform administrators only."""
    _existing_team(ctx, team_id)
    return api.TeamLimits(
        team_id=team_id, default_ingest_concurrency=ctx.settings.team_ingest_concurrency, **_limits(ctx, team_id)
    )


@router.put("/teams/{team_id}/limits", response_model=api.TeamLimits)
def put_team_limits(
    team_id: str,
    body: api.TeamLimitsPut,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.TeamLimits:
    """Cap how many of a team's node runs run at once (0 pauses its ingestion; null follows the deployment default).
    Other teams are unaffected. Platform administrators only."""
    quotas.set_ingest_concurrency(ctx.db, team_id, body.ingest_concurrency)
    audit.record(
        ctx, Actor.of(principal), Action.TEAM_LIMITS_SET, team_id=team_id, target=Target(TargetType.TEAM, team_id)
    )
    return get_team_limits(team_id, ctx)


def _budget_out(ctx: AppContext, team_id: str, provider_id: str) -> api.ProviderBudget:
    provider = ctx.providers.find(provider_id)
    if provider is None:
        raise NotFound(f"Provider {provider_id} was not found.")
    return api.ProviderBudget(
        team_id=team_id,
        provider_id=provider.id,
        provider_name=provider.name,
        daily_token_budget=quotas.get_budget(ctx.db, team_id, provider.id),
    )


@router.get("/teams/{team_id}/provider-budgets/{provider_id}", response_model=api.ProviderBudget)
def get_provider_budget(team_id: str, provider_id: str, ctx: AppContext = Depends(get_ctx)) -> api.ProviderBudget:
    """A team's daily token budget on a shared provider (null: unlimited). Platform administrators only."""
    _existing_team(ctx, team_id)
    return _budget_out(ctx, team_id, provider_id)


@router.put("/teams/{team_id}/provider-budgets/{provider_id}", response_model=api.ProviderBudget)
def put_provider_budget(
    team_id: str,
    provider_id: str,
    body: api.ProviderBudgetPut,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.ProviderBudget:
    """Cap the tokens one team may spend on a shared provider per UTC day (null lifts it), so the team cannot spend
    the provider's whole budget. Platform administrators only."""
    quotas.set_budget(ctx.db, team_id, provider_id, body.daily_token_budget)
    audit.record(
        ctx,
        Actor.of(principal),
        Action.TEAM_BUDGET_SET,
        team_id=team_id,
        target=Target(TargetType.PROVIDER, provider_id),
    )
    return _budget_out(ctx, team_id, provider_id)


@router.get("/teams/{team_id}/usage", response_model=api.TeamUsage)
def get_team_usage(
    team_id: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.TeamUsage:
    """What a team spent per provider and day over the last 30 days, its budgets and its queue. Owners of the team
    and platform administrators; a team's usage is never visible to another team."""
    authz.require_team(ctx, principal, team_id)
    running, queued = quotas.queue_counts(ctx.db, team_id)
    return api.TeamUsage(
        team_id=team_id,
        running_runs=running,
        queued_runs=queued,
        budgets=[
            api.UsageBudget(**b, used_today=quotas.used_today(ctx.db, team_id, b["provider_id"]))
            for b in quotas.budgets(ctx.db, team_id)
        ],
        usage=[api.UsageDay(**u) for u in quotas.usage(ctx.db, team_id)],
        **_limits(ctx, team_id),
    )


# ---- members ------------------------------------------------------------------------------------

CANDIDATE_MIN_CHARS = 3
CANDIDATE_LIMIT = 20
CANDIDATES_PER_MINUTE = 30


def _member_target(ctx: AppContext, username: str) -> dict[str, Any]:
    """The user a members route names. Administrators hold no memberships, so they are not found here."""
    user = ctx.accounts.user_by_name(username)
    if user is None or user["is_platform_admin"]:
        raise NotFound(f"No user named {username!r} was found.")
    return user


@router.get("/teams/{team_id}/members", response_model=api.Page[api.Member])
def get_members(
    team_id: str,
    params: PageParams = Depends(page_params),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Page[api.Member]:
    """A team's members and their roles. Owners of the team and platform administrators only."""
    authz.require_team(ctx, principal, team_id)
    part, next_cursor = params.page(list_members(ctx.db, team_id))
    return api.Page[api.Member](items=[api.Member(**m) for m in part], next_cursor=next_cursor)


@router.get("/teams/{team_id}/member-candidates", response_model=list[api.MemberCandidate])
def get_member_candidates(
    team_id: str,
    q: str = Query(description="Part of a username or display name, at least 3 characters."),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> list[api.MemberCandidate]:
    """People who could be added to the team, by username or display name and nothing else. Rate-limited, and
    never a listing: a search needs at least 3 characters."""
    authz.require_team(ctx, principal, team_id)
    if len(q.strip()) < CANDIDATE_MIN_CHARS:
        raise ValidationFailed(f"Type at least {CANDIDATE_MIN_CHARS} characters to search for a person.")
    if not ctx.rate_window.allow(("member-candidates", principal.user_id or "-"), CANDIDATES_PER_MINUTE):
        raise RateLimited("Too many searches; try again in a minute.")
    return [api.MemberCandidate(**c) for c in member_candidates(ctx.db, team_id, q, CANDIDATE_LIMIT)]


@router.put("/teams/{team_id}/members/{username}", response_model=api.Member)
def put_member(
    team_id: str,
    username: str,
    body: api.MemberPut,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Member:
    """Add a user to the team with a role, or change their role. The last owner cannot be demoted."""
    authz.require_team(ctx, principal, team_id)
    user = _member_target(ctx, username)
    if user["status"] != "active":
        raise Conflict("That account is disabled.")
    change = set_member_role(ctx.db, team_id, user["id"], body.role)
    if change != "unchanged":
        audit.record(
            ctx,
            Actor.of(principal),
            Action.MEMBERSHIP_SET,
            team_id=team_id,
            target=Target(TargetType.USER, user["id"]),
        )
    member = next(m for m in list_members(ctx.db, team_id) if m["username"] == user["username"])
    return api.Member(**member)


@router.delete("/teams/{team_id}/members/{username}", status_code=204)
def delete_member(
    team_id: str,
    username: str,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> Response:
    """Remove a user from the team. Keys they made for it are revoked in the same transaction, and their access
    ends on their next call. The last owner cannot be removed."""
    authz.require_team(ctx, principal, team_id)
    user = ctx.accounts.user_by_name(username)
    if user is None:
        raise NotFound("That user is not a member of this team.")
    revoked = remove_member(ctx.db, team_id, user["id"])
    actor = Actor.of(principal)
    audit.record(ctx, actor, Action.MEMBERSHIP_REMOVE, team_id=team_id, target=Target(TargetType.USER, user["id"]))
    for key in revoked:
        audit.record(
            ctx,
            actor,
            Action.KEY_REVOKE,
            team_id=team_id,
            target=Target(TargetType.KEY, key["id"]),
            key_details=KeyDetails(key["created_by_user_id"], key["scope"]),
        )
    return Response(status_code=204)
