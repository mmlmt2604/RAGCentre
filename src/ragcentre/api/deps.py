"""FastAPI dependencies: the application context and the resolved principal."""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Header, Request

from ragcentre.api.authz import TEAM_HEADER, resolve_team
from ragcentre.api.principal import Principal, anonymous
from ragcentre.context import AppContext
from ragcentre.errors import Unauthorized


def get_ctx(request: Request) -> AppContext:
    ctx: AppContext = request.app.state.ctx
    return ctx


def get_principal(request: Request) -> Principal:
    """The principal the request guard resolved.

    When the guard is absent (``create_app(None)`` for OpenAPI generation) it reports an anonymous
    principal; no request is served in that configuration.
    """
    principal: Principal = request.scope.get("ragcentre_principal") or anonymous()
    return principal


def require_session(principal: Principal = Depends(get_principal)) -> Principal:
    """Reject non-session callers. Account/keys endpoints are browser-session only, even for
    full keys, so a leaked bearer credential cannot mint accounts or keys."""
    if principal.kind != "session":
        raise Unauthorized("Sign in to use this endpoint.")
    return principal


def get_team(
    selector: str | None = Header(default=None, alias=TEAM_HEADER, description="Team id or slug"),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    """The team a collection route acts for."""
    team = resolve_team(ctx, principal, selector)
    assert team is not None
    return team


def get_team_or_none(
    selector: str | None = Header(default=None, alias=TEAM_HEADER, description="Team id or slug"),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any] | None:
    """Like :func:`get_team`, for reads: no team at all yields ``None`` instead of an error."""
    return resolve_team(ctx, principal, selector, allow_none=True)
