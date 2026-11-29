"""Team endpoints, for platform administrators."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from ragcentre.api.deps import get_ctx
from ragcentre.api.pagination import PageParams, page_params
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
def post_team(body: api.TeamCreate, ctx: AppContext = Depends(get_ctx)) -> api.Team:
    return _out(create_team(ctx.db, body.name, body.slug))


@router.get("/teams/{team_id}", response_model=api.Team)
def get_team(team_id: str, ctx: AppContext = Depends(get_ctx)) -> api.Team:
    row = ctx.db.one("SELECT * FROM teams WHERE id = ?", (team_id,))
    if row is None:
        raise _not_found(team_id)
    return _out(dict(row))


@router.patch("/teams/{team_id}", response_model=api.Team)
def patch_team(team_id: str, body: api.TeamPatch, ctx: AppContext = Depends(get_ctx)) -> api.Team:
    """Change a team's name, slug, status or external group mapping. Only the fields sent change."""
    team = update_team(ctx.db, team_id, body.model_dump(exclude_unset=True))
    if team is None:
        raise _not_found(team_id)
    return _out(team)
