"""Read the audit log and the query counters (the log is written by :mod:`ragcentre.audit`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from ragcentre.api import authz
from ragcentre.api.deps import get_ctx, get_principal
from ragcentre.api.pagination import PageParams, page_params
from ragcentre.api.principal import Principal
from ragcentre.context import AppContext
from ragcentre.errors import ValidationFailed
from ragcentre.models import api

router = APIRouter(tags=["audit"])

_ACTOR_KINDS = ("session", "key", "anonymous")


def _events(
    ctx: AppContext,
    params: PageParams,
    *,
    team_id: str | None,
    action: str | None,
    actor_id: str | None,
    actor_kind: str | None,
    since: str | None,
    until: str | None,
) -> api.Page[api.AuditEvent]:
    if actor_kind is not None and actor_kind not in _ACTOR_KINDS:
        raise ValidationFailed(f"actor_kind must be one of {', '.join(_ACTOR_KINDS)}.")
    where: list[str] = []
    args: list[Any] = []
    for column, value in (("team_id", team_id), ("action", action), ("actor_id", actor_id), ("actor_kind", actor_kind)):
        if value is not None:
            where.append(f"{column} = ?")
            args.append(value)
    if since is not None:
        where.append("at >= ?")
        args.append(since)
    if until is not None:
        where.append("at < ?")
        args.append(until)
    sql = "SELECT * FROM audit_events" + (f" WHERE {' AND '.join(where)}" if where else "")
    rows = ctx.db.all(sql + " ORDER BY at DESC, id DESC LIMIT ? OFFSET ?", (*args, params.limit + 1, params.offset))
    part, next_cursor = params.from_overfetch(rows)
    return api.Page[api.AuditEvent](
        items=[api.AuditEvent.model_validate(dict(r)) for r in part], next_cursor=next_cursor
    )


@router.get("/teams/{team_id}/audit", response_model=api.Page[api.AuditEvent])
def get_team_audit(
    team_id: str,
    action: str | None = Query(default=None, description="Only this action, for example corpus.update."),
    actor_id: str | None = Query(default=None, description="Only events by this user or key id."),
    actor_kind: str | None = Query(default=None, description="session, key or anonymous."),
    since: str | None = Query(default=None, description="Only events at or after this UTC ISO-8601 time."),
    until: str | None = Query(default=None, description="Only events before this UTC ISO-8601 time."),
    params: PageParams = Depends(page_params),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Page[api.AuditEvent]:
    """What happened in one team, newest first. Owners of the team and platform administrators only."""
    authz.require_team(ctx, principal, team_id)
    return _events(
        ctx,
        params,
        team_id=team_id,
        action=action,
        actor_id=actor_id,
        actor_kind=actor_kind,
        since=since,
        until=until,
    )


@router.get("/teams/{team_id}/query-counts", response_model=api.Page[api.QueryCount])
def get_team_query_counts(
    team_id: str,
    since: str | None = Query(default=None, description="Only hours at or after this UTC hour (YYYY-MM-DDTHH)."),
    until: str | None = Query(default=None, description="Only hours before this UTC hour (YYYY-MM-DDTHH)."),
    params: PageParams = Depends(page_params),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Page[api.QueryCount]:
    """How many queries a team ran per hour and kind of caller, newest hour first."""
    authz.require_team(ctx, principal, team_id)
    where, args = ["team_id = ?"], [team_id]
    if since is not None:
        where.append("hour >= ?")
        args.append(since[:13])
    if until is not None:
        where.append("hour < ?")
        args.append(until[:13])
    rows = ctx.db.all(
        f"SELECT * FROM team_query_counts WHERE {' AND '.join(where)} "
        "ORDER BY hour DESC, principal_kind LIMIT ? OFFSET ?",
        (*args, params.limit + 1, params.offset),
    )
    part, next_cursor = params.from_overfetch(rows)
    return api.Page[api.QueryCount](
        items=[api.QueryCount.model_validate(dict(r)) for r in part], next_cursor=next_cursor
    )


@router.get("/audit", response_model=api.Page[api.AuditEvent])
def get_audit(
    team_id: str | None = Query(default=None, description="Only events of this team."),
    action: str | None = Query(default=None),
    actor_id: str | None = Query(default=None),
    actor_kind: str | None = Query(default=None),
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
    params: PageParams = Depends(page_params),
    ctx: AppContext = Depends(get_ctx),
) -> api.Page[api.AuditEvent]:
    """Every team's events, and the ones that belong to no team, newest first. Platform administrators only."""
    return _events(
        ctx,
        params,
        team_id=team_id,
        action=action,
        actor_id=actor_id,
        actor_kind=actor_kind,
        since=since,
        until=until,
    )
