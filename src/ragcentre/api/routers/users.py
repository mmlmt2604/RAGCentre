"""Users and their setup links, for platform administrators.

A user is created without a password. The response carries a one-time link; whoever opens it chooses the
password and is signed in (see ``/auth/setup-link/{token}``). The token is shown once and stored only as a hash.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from ragcentre import audit
from ragcentre.api.deps import get_ctx, get_principal
from ragcentre.api.pagination import PageParams, page_params
from ragcentre.api.principal import Principal
from ragcentre.audit import Action, Actor, KeyDetails, Target, TargetType
from ragcentre.context import AppContext
from ragcentre.errors import NotFound, ValidationFailed
from ragcentre.models import api

router = APIRouter(tags=["users"])


def _out(user: dict[str, Any]) -> api.User:
    return api.User(
        id=user["id"],
        username=user["username"],
        display_name=user["display_name"],
        status=user["status"],
        is_platform_admin=bool(user["is_platform_admin"]),
        created_at=user["created_at"],
        memberships=[api.Membership(**m) for m in user["memberships"]],
        setup_pending=user["setup_pending"],
    )


def _one(ctx: AppContext, user_id: str) -> dict[str, Any]:
    found = ctx.accounts.list_users(user_id)
    if not found:
        raise NotFound(f"User {user_id} was not found.")
    return found[0]


def _team_id(ctx: AppContext, ref: str | None) -> str | None:
    """A team named by id or slug, as its id. Platform administrators may name any team."""
    if ref is None:
        return None
    team = ctx.accounts.team_ref(ref)
    if team is None:
        raise NotFound(f"Team {ref} was not found.")
    return str(team["id"])


def _record_revoked(ctx: AppContext, actor: Actor, revoked: list[dict[str, Any]] | None) -> None:
    for key in revoked or []:
        audit.record(
            ctx,
            actor,
            Action.KEY_REVOKE,
            team_id=key["team_id"],
            target=Target(TargetType.KEY, key["id"]),
            key_details=KeyDetails(key["created_by_user_id"], key["scope"]),
        )


@router.get("/users", response_model=api.Page[api.User])
def get_users(params: PageParams = Depends(page_params), ctx: AppContext = Depends(get_ctx)) -> api.Page[api.User]:
    part, next_cursor = params.page(ctx.accounts.list_users())
    return api.Page[api.User](items=[_out(u) for u in part], next_cursor=next_cursor)


@router.post("/users", response_model=api.UserCreated, status_code=201)
def post_user(
    body: api.UserCreate, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.UserCreated:
    """Create a user and the one-time link they use to choose a password (shown only in this response)."""
    team_id = _team_id(ctx, body.team_id)
    user, link = ctx.accounts.create_user(
        body.username,
        body.display_name,
        team_id=team_id,
        role=body.role,
        is_platform_admin=body.is_platform_admin,
        created_by=principal.user_id,
    )
    actor, target = Actor.of(principal), Target(TargetType.USER, user["id"])
    audit.record(ctx, actor, Action.USER_CREATE, team_id=team_id, target=target)
    audit.record(ctx, actor, Action.SETUP_LINK_CREATE, team_id=team_id, target=target)
    return api.UserCreated(user=_out(_one(ctx, user["id"])), setup_link=api.SetupLink(**link))


@router.get("/users/{user_id}", response_model=api.User)
def get_user(user_id: str, ctx: AppContext = Depends(get_ctx)) -> api.User:
    return _out(_one(ctx, user_id))


@router.get("/users/{user_id}/keys", response_model=api.Page[api.ApiKey])
def get_user_keys(user_id: str, ctx: AppContext = Depends(get_ctx)) -> api.Page[api.ApiKey]:
    """The keys this user created, in every team. Disabling the user revokes all of them."""
    _one(ctx, user_id)
    return api.Page[api.ApiKey](
        items=[api.ApiKey(**k) for k in ctx.accounts.list_keys_of_user(user_id)], next_cursor=None
    )


@router.patch("/users/{user_id}", response_model=api.User)
def patch_user(
    user_id: str,
    body: api.UserPatch,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.User:
    """Change a display name, or disable or re-enable the user.

    Disabling ends the user's sessions and revokes the API keys they created, in one transaction. Enabling
    brings neither back.
    """
    if body.display_name is None and body.status is None:
        raise ValidationFailed("Send a display name or a status.")
    actor, target = Actor.of(principal), Target(TargetType.USER, user_id)
    if body.display_name is not None:
        ctx.accounts.update_user(user_id, display_name=body.display_name)
        audit.record(ctx, actor, Action.USER_UPDATE, target=target)
    if body.status is not None:
        _, revoked = ctx.accounts.set_user_status(user_id, body.status)
        if revoked is not None:  # a status that did not change is not an event
            audit.record(
                ctx, actor, Action.USER_DISABLE if body.status == "disabled" else Action.USER_ENABLE, target=target
            )
            _record_revoked(ctx, actor, revoked)
    return _out(_one(ctx, user_id))


@router.post("/users/{user_id}/setup-link", response_model=api.SetupLink, status_code=201)
def post_setup_link(
    user_id: str,
    body: api.SetupLinkIssue | None = None,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.SetupLink:
    """Issue a new setup link, replacing the user's unused one. Redeeming it sets their password."""
    body = body or api.SetupLinkIssue()
    team_id = _team_id(ctx, body.team_id)
    link = ctx.accounts.reissue_setup_link(user_id, team_id=team_id, role=body.role, created_by=principal.user_id)
    audit.record(
        ctx, Actor.of(principal), Action.SETUP_LINK_CREATE, team_id=team_id, target=Target(TargetType.USER, user_id)
    )
    return api.SetupLink(**link)
