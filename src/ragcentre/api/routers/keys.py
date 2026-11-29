"""Named API keys for MCP, CLI and other non-browser clients. Session-only."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Response

from ragcentre import audit
from ragcentre.api import authz
from ragcentre.api.capabilities import Capability
from ragcentre.api.deps import get_ctx, get_principal, get_team, require_session
from ragcentre.api.principal import Principal
from ragcentre.audit import Action, Actor, KeyDetails, Target, TargetType
from ragcentre.context import AppContext
from ragcentre.errors import NotFound
from ragcentre.models import api

router = APIRouter(tags=["keys"], dependencies=[Depends(require_session)])


@router.get("/keys", response_model=api.Page[api.ApiKey])
def list_keys(
    ctx: AppContext = Depends(get_ctx),
    team: dict[str, Any] = Depends(get_team),
    principal: Principal = Depends(get_principal),
) -> api.Page[api.ApiKey]:
    access = authz.access_in(ctx, principal, team["id"])
    assert access is not None
    creator = None if Capability.KEYS_MANAGE in access.capabilities else principal.user_id
    items = [api.ApiKey(**k) for k in ctx.accounts.list_keys(team["id"], creator_id=creator)]
    return api.Page[api.ApiKey](items=items, next_cursor=None)


@router.post("/keys", response_model=api.ApiKeyCreated, status_code=201)
def create_key(
    body: api.ApiKeyCreate,
    ctx: AppContext = Depends(get_ctx),
    team: dict[str, Any] = Depends(get_team),
    principal: Principal = Depends(get_principal),
) -> api.ApiKeyCreated:
    """Mint a key pinned to the team the request is addressed to."""
    assert principal.user_id is not None
    created = ctx.accounts.create_key(
        body.name, body.scope, team_id=team["id"], created_by_user_id=principal.user_id, expires_at=body.expires_at
    )
    audit.record(
        ctx,
        Actor.of(principal),
        Action.KEY_CREATE,
        team_id=team["id"],
        target=Target(TargetType.KEY, created["id"]),
        key_details=KeyDetails(created["created_by_user_id"], created["scope"]),
    )
    return api.ApiKeyCreated(**created)


@router.delete("/keys/{key_id}", status_code=204)
def delete_key(
    key_id: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> Response:
    team_id = authz.require_key(ctx, principal, key_id)
    key = ctx.accounts.get_key(key_id)
    if key is None or not ctx.accounts.revoke_key(key_id):
        raise NotFound(f"Key {key_id} was not found.")
    audit.record(
        ctx,
        Actor.of(principal),
        Action.KEY_REVOKE,
        team_id=team_id,
        target=Target(TargetType.KEY, key_id),
        key_details=KeyDetails(key["created_by_user_id"], key["scope"]),
    )
    return Response(status_code=204)
