"""FastAPI dependencies: the application context and the resolved principal."""

from __future__ import annotations

from fastapi import Depends, Request

from ragcentre.api.principal import ANONYMOUS, Principal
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
    principal: Principal = request.scope.get("ragcentre_principal", ANONYMOUS)
    return principal


def require_session(principal: Principal = Depends(get_principal)) -> Principal:
    """Reject non-session callers. Account/keys endpoints are browser-session only, even for the
    legacy admin token and full keys, so a leaked bearer credential cannot mint accounts or keys."""
    if principal.kind != "session":
        raise Unauthorized("Sign in to use this endpoint.")
    return principal
