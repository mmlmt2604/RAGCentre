"""Team endpoints, for platform administrators."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from ragcentre import audit
from ragcentre.api.deps import get_ctx, get_principal
from ragcentre.api.pagination import PageParams, page_params
from ragcentre.api.principal import Principal
from ragcentre.audit import Action, Actor, Target, TargetType
from ragcentre.context import AppContext
from ragcentre.errors import NotFound
from ragcentre.models import api
from ragcentre.teams import create_team, list_teams, update_team

router = APIRouter(tags=["teams"])


def _out(row: dict[str, Any]) -> api.Team:
    return api.Team.model_validate({**row, "external_allow_owner": bool(row["external_allow_owner"])})


def _not_found(team_id: str) -> NotFound:
    return NotFound(f"Team {team_id} was not found.")


@router.get("/teams", response_model=api.Page[api.Team])
def get_teams(params: PageParams = Depends(page_params), ctx: AppContext = Depends(get_ctx)) -> api.Page[api.Team]:
    teams = list_teams(ctx.db)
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
