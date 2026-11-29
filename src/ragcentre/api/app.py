"""FastAPI application factory. Every endpoint is a synchronous ``def``."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from ragcentre import __version__, audit
from ragcentre.api import authz
from ragcentre.api.capabilities import KEY_CAPABILITIES, PLATFORM_ONLY
from ragcentre.api.policy import POLICY, WEBSOCKET, Policy, PolicyTable, RoutePolicy
from ragcentre.api.principal import NONE, READ, Principal, csrf_valid, resolve_principal
from ragcentre.api.proxy import TrustedProxies
from ragcentre.api.routers import ROUTERS
from ragcentre.api.ui import UiApp, is_api_path
from ragcentre.context import AppContext
from ragcentre.errors import (
    ACCOUNT_DISABLED,
    SESSION_ENDED,
    ErrorCode,
    Forbidden,
    RagError,
    TeamArchived,
    TeamConflict,
)
from ragcentre.logs import redact

log = logging.getLogger("ragcentre.api")

_STATUS_CODES = {
    400: ErrorCode.VALIDATION_ERROR,
    401: ErrorCode.UNAUTHORIZED,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.NOT_FOUND,
    409: ErrorCode.CONFLICT,
    413: ErrorCode.PAYLOAD_TOO_LARGE,
    415: ErrorCode.UNSUPPORTED_MEDIA_TYPE,
    422: ErrorCode.VALIDATION_ERROR,
}


def error_response(status: int, code: str, message: str, details: dict[str, Any] | None = None) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": redact(message)}
    if details is not None:
        body["details"] = details
    return JSONResponse(
        {"error": body},
        status_code=status,
        headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"},
    )


def _record_denied(request: Request, exc: RagError) -> None:
    """Write the audit row for a call authorization refused. Nothing here can change the response."""
    try:
        ctx: AppContext | None = request.app.state.ctx
        principal: Principal | None = request.scope.get("ragcentre_principal")
        if ctx is None or principal is None:
            return
        cache = principal.request_cache
        # ``authz`` marks the refusals it makes; a 403 or a team conflict raised anywhere else is a denial too.
        if "denied_team" not in cache and not isinstance(exc, (Forbidden, TeamArchived, TeamConflict)):
            return
        audit.record_denied(
            ctx,
            principal,
            audit.Outcome(exc.error_code.value),
            team_id=cache.get("denied_team", cache.get("team_id")),
            route=cache.get("route"),
        )
    except Exception:
        log.exception("denied call was not audited")


def _rag_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RagError)
    response = error_response(exc.http_status, exc.error_code.value, exc.message, exc.details)
    _record_denied(request, exc)
    return response


def _validation_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    problems = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()) if p not in ("body",))
        problems.append({"path": loc, "message": str(err.get("msg", ""))})
    summary = "; ".join(f"{p['path']}: {p['message']}" if p["path"] else p["message"] for p in problems[:5])
    return error_response(422, ErrorCode.VALIDATION_ERROR.value, f"Invalid request: {summary}", {"problems": problems})


def _http_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    code = _STATUS_CODES.get(exc.status_code, ErrorCode.VALIDATION_ERROR)
    message = str(exc.detail) if exc.detail else "Request failed."
    if exc.status_code == 404 and message == "Not Found":
        message = "No such endpoint."
    if exc.status_code == 405:
        message = "Method not allowed on this endpoint."
    return error_response(exc.status_code, code.value, message)


def _unhandled(_: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error", exc_info=exc)
    return error_response(500, ErrorCode.INTERNAL_ERROR.value, "Internal server error.")


class RequestGuard:
    """Authenticate before routing and bound the body before request parsing.

    Resolves one of two credential types to a principal: a named API key (read or full) tied to one
    team, or a browser session cookie. What each route requires is read from the policy table in
    :mod:`ragcentre.api.policy`; the guard enforces the credential-level rules (who is signed in, a
    read key's reach, platform-only routes) and hands the matched entry to :mod:`ragcentre.api.authz`,
    which enforces roles per team inside the handler. Only HTTP and lifespan scopes pass; a WebSocket
    is refused unless the table lists its path. Every API response is marked uncacheable and varies on
    the team header.
    """

    def __init__(self, app: ASGIApp, ctx: AppContext, policy: PolicyTable = POLICY) -> None:
        self.app = app
        self.ctx = ctx
        self.policy = policy
        self.limit = ctx.settings.max_upload_bytes

    def _entry(self, scope: Scope, method: str) -> RoutePolicy | None:
        """The table entry for this request. A path with empty or dot segments or an encoded slash
        matches no entry, so it is never public and never reachable with a read key."""
        path = get_route_path(scope)
        raw_path = scope.get("raw_path", b"").lower()
        if "//" in path or "\\" in path or {".", ".."}.intersection(path.split("/")) or b"%2f" in raw_path:
            return None
        return self.policy.lookup(method, path)

    def _refusal(
        self, principal: Principal, entry: RoutePolicy | None, headers: Headers
    ) -> tuple[JSONResponse, audit.Outcome | None] | None:
        """The refusal for a credential-level problem and the audit outcome of a denial, or ``None`` when the
        request may continue. An unauthenticated refusal has no outcome: it is not audited."""
        if principal.scope == NONE:
            problem = principal.request_cache.get("session_problem")
            if problem == "expired":
                return error_response(401, ErrorCode.SESSION_EXPIRED.value, SESSION_ENDED), None
            if problem == "disabled":
                return error_response(401, ErrorCode.USER_DISABLED.value, ACCOUNT_DISABLED), None
            if headers.get("authorization", "").lower().startswith("bearer "):
                response = error_response(401, ErrorCode.UNAUTHORIZED.value, "This key is unknown or was revoked.")
            else:
                response = error_response(
                    401,
                    ErrorCode.UNAUTHORIZED.value,
                    "Authentication required. Send 'Authorization: Bearer <key>' or sign in.",
                )
            response.headers["WWW-Authenticate"] = "Bearer"
            return response, None
        if (
            principal.kind == "key"
            and principal.scope == READ
            and not (entry is not None and entry.policy in {Policy.READ, Policy.PUBLIC})
        ):
            response = error_response(403, ErrorCode.FORBIDDEN.value, "This key can read but cannot access this route.")
            return response, audit.Outcome.FORBIDDEN
        if (
            principal.kind == "key"
            and entry is not None
            and entry.capability is not None
            and entry.capability not in KEY_CAPABILITIES[principal.scope]
        ):
            error = authz.forbidden(None, entry.capability, principal, entry.action)
            return error_response(error.http_status, error.error_code.value, error.message), audit.Outcome.FORBIDDEN
        if entry is not None and entry.capability in PLATFORM_ONLY and not principal.platform_admin:
            error = authz.forbidden(None, entry.capability, principal, entry.action)
            return (
                error_response(error.http_status, error.error_code.value, error.message),
                audit.Outcome.FORBIDDEN,
            )
        selector = headers.get(authz.TEAM_HEADER, "").strip()
        if principal.kind == "key" and selector:
            team = self.ctx.db.one("SELECT slug FROM teams WHERE id = ?", (principal.team_id,))
            if team is None or selector not in (principal.team_id, team["slug"]):
                from ragcentre.teams import find_team

                named = find_team(self.ctx.db, selector)
                principal.request_cache["denied_team"] = named["id"] if named is not None else None
                return error_response(
                    400,
                    ErrorCode.TEAM_CONFLICT.value,
                    f"This key belongs to one team. The {authz.TEAM_HEADER} header names a different team, so leave it out.",
                ), audit.Outcome.TEAM_CONFLICT
        return None

    async def _websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass a WebSocket only when the table lists its path and the credential meets the entry's policy.

        A cookie session is refused even then: browsers send cookies on cross-site sockets and no
        listed route has an Origin check yet.
        """
        entry = self._entry(scope, WEBSOCKET)
        principal = resolve_principal(self.ctx, Headers(scope=scope))
        scope["ragcentre_principal"] = principal
        principal.request_cache["route"] = entry
        allowed = entry is not None
        if entry is not None and entry.policy is not Policy.PUBLIC and self.ctx.accounts.has_accounts():
            allowed = principal.kind == "key" and (principal.scope != READ or entry.policy is Policy.READ)
        if not allowed:
            await WebSocketClose(code=1008)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await self._websocket(scope, receive, send)
            return
        if scope["type"] != "http":
            if scope["type"] == "lifespan":
                await self.app(scope, receive, send)
            return

        if is_api_path(get_route_path(scope)):
            original_send = send

            async def secured_send(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = MutableHeaders(scope=message)
                    headers.setdefault("X-Content-Type-Options", "nosniff")
                    policy = "sandbox"
                    if get_route_path(scope) in {"/v1/docs", "/v1/docs/oauth2-redirect"}:
                        policy += " allow-scripts allow-same-origin"
                    headers.setdefault("Content-Security-Policy", policy)
                    headers["Cache-Control"] = "no-store"
                    vary = [v.strip() for v in headers.get("Vary", "").split(",") if v.strip()]
                    if authz.TEAM_HEADER.lower() not in (v.lower() for v in vary):
                        headers["Vary"] = ", ".join([*vary, authz.TEAM_HEADER])
                await original_send(message)

            send = secured_send

        headers = Headers(scope=scope)
        path = get_route_path(scope)
        principal = resolve_principal(self.ctx, headers)
        scope["ragcentre_principal"] = principal
        entry = self._entry(scope, scope["method"])
        principal.request_cache["route"] = entry
        public = entry is not None and entry.policy is Policy.PUBLIC

        if not public and not self.ctx.accounts.has_accounts():
            principal.request_cache["open"] = principal.kind == "none"  # first run: nothing to protect yet
        elif not public or (path == "/v1/auth/whoami" and headers.get("authorization")):
            refusal = self._refusal(principal, entry, headers)
            if refusal is not None:
                denied, outcome = refusal
                await denied(scope, receive, send)
                if outcome is not None:
                    await run_in_threadpool(
                        audit.record_denied,
                        self.ctx,
                        principal,
                        outcome,
                        team_id=principal.request_cache.get("denied_team"),
                        route=entry,
                    )
                return

        if (
            not public
            and principal.kind == "session"
            and scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}
            and is_api_path(path)
            and not csrf_valid(headers, principal, scheme=scope["scheme"])
        ):
            await error_response(403, ErrorCode.CSRF_INVALID.value, "Missing or invalid CSRF token.")(
                scope, receive, send
            )
            return

        too_large = "Request body exceeds the upload limit."
        lengths = headers.getlist("content-length")
        if lengths:
            length = lengths[0]
            if len(lengths) != 1 or not (length.isascii() and length.isdecimal()):
                await error_response(400, ErrorCode.VALIDATION_ERROR.value, "Invalid Content-Length.")(
                    scope, receive, send
                )
                return
            digits = length.lstrip("0") or "0"
            if len(digits) > len(str(self.limit)) or int(digits) > self.limit:
                await error_response(413, ErrorCode.PAYLOAD_TOO_LARGE.value, too_large)(scope, receive, send)
                return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    raise StarletteHTTPException(413, too_large)
            return message

        await self.app(scope, limited_receive, send)


def create_app(ctx: AppContext | None, ui_dir: Path | None = None) -> FastAPI:
    """The API under ``/v1`` and the built web UI at ``/`` (``ui_dir`` overrides its location)."""
    app = FastAPI(
        title="RAGCentre",
        version=__version__,
        docs_url="/v1/docs",
        swagger_ui_oauth2_redirect_url="/v1/docs/oauth2-redirect",
        openapi_url="/v1/openapi.json",
        redoc_url=None,
    )
    app.state.ctx = ctx
    if ctx is not None:
        app.add_middleware(RequestGuard, ctx=ctx)
        if ctx.settings.trusted_proxies:  # added last, so it runs first and the guard sees the real client
            app.add_middleware(TrustedProxies, entries=ctx.settings.trusted_proxies)
    app.add_exception_handler(RagError, _rag_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unhandled)
    for router in ROUTERS:
        app.include_router(router, prefix="/v1")
    # Last, so every API route matches first.
    app.mount("/", UiApp(ui_dir), name="ui")
    return app
