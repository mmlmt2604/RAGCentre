"""Authentication: first-run setup, login, logout, password change, current user and CSRF."""

from __future__ import annotations

import ipaddress
import logging
import threading
from collections.abc import Mapping
from typing import Any, cast

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse

from ragcentre import audit
from ragcentre.accounts import SESSION_COOKIE, normalize_username
from ragcentre.accounts.oidc import BINDING_COOKIE, PENDING_SECONDS, SsoFailed, sign_in
from ragcentre.api import authz
from ragcentre.api.capabilities import Capability
from ragcentre.api.deps import get_ctx, get_principal, require_session
from ragcentre.api.principal import Principal
from ragcentre.audit import Action, Actor, Outcome, Target, TargetType
from ragcentre.context import AppContext
from ragcentre.errors import InvalidCredentials, NotFound, RateLimited, SetupLinkExpired, SetupUnavailable
from ragcentre.models import api
from ragcentre.teams import memberships_of

router = APIRouter(tags=["auth"])
log = logging.getLogger("ragcentre.oidc")
SSO_COOKIE_PATH = "/v1/auth/oidc"


_verify_sem = threading.BoundedSemaphore(4)


def _me(ctx: AppContext, user: Mapping[str, Any]) -> api.Me:
    admin = bool(user["is_platform_admin"])
    memberships = [] if admin else memberships_of(ctx.db, user["id"]).values()
    return api.Me(
        id=user["id"],
        username=user["username"],
        display_name=user["display_name"],
        is_platform_admin=admin,
        memberships=[
            api.Membership(team_id=m["team_id"], team_slug=m["team_slug"], team_name=m["team_name"], role=m["role"])
            for m in memberships
        ],
    )


def _login_failed(ctx: AppContext, username: str) -> None:
    """Record a failed login against the account it tried, when there is one. The name typed is never stored."""
    row = ctx.db.one("SELECT id FROM users WHERE username = ?", (normalize_username(username),))
    target = Target(TargetType.USER, row["id"]) if row is not None else None
    audit.record(ctx, Actor.anonymous(), Action.AUTH_LOGIN_FAILED, target=target, outcome=Outcome.INVALID_CREDENTIALS)


def _setup_allowed(ctx: AppContext) -> bool:
    if ctx.settings.allow_remote_setup:
        return True
    host = ctx.settings.host
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _secure(ctx: AppContext, request: Request) -> bool:
    return request.url.scheme == "https" or ctx.settings.cookie_secure


def _set_session_cookie(
    ctx: AppContext, response: Response, request: Request, token: str, *, max_age: int | None = None
) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        path="/",
        secure=_secure(ctx, request),
        max_age=ctx.settings.session_absolute_seconds if max_age is None else max_age,
    )


@router.get("/auth/config", response_model=api.AuthConfig)
def auth_config(ctx: AppContext = Depends(get_ctx)) -> api.AuthConfig:
    has = ctx.accounts.has_accounts()
    return api.AuthConfig(
        auth_required=has,
        setup_required=not has,
        login_available=has,
        setup_allowed=_setup_allowed(ctx),
        sso_enabled=ctx.settings.oidc_enabled,
        local_login_enabled=not ctx.accounts.local_login_off(),
    )


@router.get("/auth/whoami", response_model=api.WhoAmI, response_model_exclude_none=True)
def whoami(
    request: Request, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.WhoAmI:
    result = api.WhoAmI(scope=principal.scope, kind=principal.kind)
    selector = request.headers.get(authz.TEAM_HEADER)
    if principal.kind == "key" or (principal.kind == "session" and selector):
        team = authz.resolve_team(ctx, principal, selector)
        assert team is not None
        access = authz.access_in(ctx, principal, team["id"])
        assert access is not None
        result.team_id, result.team_name, result.team_slug = team["id"], team["name"], team["slug"]
        result.effective_scope = "full" if Capability.CORPUS_WRITE in access.capabilities else "read"
        if principal.kind == "key":
            key = principal.request_cache["key"]
            result.key_id, result.key_name, result.expires_at = key["id"], key["name"], key["expires_at"]
            result.role_cap = key["role_cap"]
        else:
            result.role_cap = "platform_admin" if principal.platform_admin else cast(api.RoleCap, access.role)
    if principal.kind == "session":
        assert principal.user_id is not None
        user = ctx.accounts.user(principal.user_id)
        assert user is not None
        result.user = _me(ctx, user)
    return result


@router.post("/auth/setup", response_model=api.AuthSession, status_code=201)
def setup(
    body: api.SetupRequest, request: Request, response: Response, ctx: AppContext = Depends(get_ctx)
) -> api.AuthSession:
    if ctx.accounts.has_accounts():
        raise SetupUnavailable("An account already exists; sign in instead.")
    if not _setup_allowed(ctx):
        raise SetupUnavailable("First-run setup is unavailable on this bind; run 'ragcentre account init' locally.")
    user = ctx.accounts.create_account(body.username, body.display_name, body.password, team_name=body.team_name)
    token, csrf = ctx.accounts.create_session(user["id"], expected_auth_version=user["auth_version"])
    _set_session_cookie(ctx, response, request, token)
    return api.AuthSession(csrf=csrf, user=_me(ctx, user))


@router.post("/auth/login", response_model=api.AuthSession)
def login(
    body: api.LoginRequest, request: Request, response: Response, ctx: AppContext = Depends(get_ctx)
) -> api.AuthSession:
    username = normalize_username(body.username)[:64]
    address = request.client.host if request.client else "local"
    throttle = ctx.login_throttle
    throttle.wait(username, address)  # a client that keeps failing waits; no one is ever locked out
    with _verify_sem:
        user = ctx.accounts.verify_login(body.username, body.password)
    if user is None or not ctx.accounts.may_use_password(user["id"]):
        throttle.failed(username, address)
        _login_failed(ctx, body.username)
        raise InvalidCredentials("Wrong username or password.")
    try:
        token, csrf = ctx.accounts.create_session(user["id"], expected_auth_version=user["auth_version"])
    except InvalidCredentials:
        throttle.failed(username, address)
        _login_failed(ctx, body.username)
        raise
    throttle.succeeded(username, address)
    audit.record(ctx, Actor.session(user["id"]), Action.AUTH_LOGIN)
    _set_session_cookie(ctx, response, request, token)
    return api.AuthSession(csrf=csrf, user=_me(ctx, user))


SSO_REQUESTS_PER_MINUTE = 30
SSO_FAILED_PATH = "/login?sso=failed"


def _sso_guard(ctx: AppContext, request: Request) -> None:
    if not ctx.settings.oidc_enabled:
        raise NotFound("Single sign-on is not set up.")
    address = request.client.host if request.client else "local"
    if not ctx.rate_window.allow(("sso", address), SSO_REQUESTS_PER_MINUTE):
        raise RateLimited("Too many attempts; try again in a minute.")


def _sso_failed(ctx: AppContext, request: Request, reason: str) -> Response:
    """Send the browser back to the sign-in page. What went wrong goes to the log only: the page says no more
    than that sign-in did not work."""
    log.info("single sign-on failed", extra={"reason": reason})
    audit.record(ctx, Actor.anonymous(), Action.AUTH_LOGIN_FAILED, outcome=Outcome.INVALID_CREDENTIALS)
    response = RedirectResponse(SSO_FAILED_PATH, status_code=302)
    response.delete_cookie(BINDING_COOKIE, path=SSO_COOKIE_PATH, secure=_secure(ctx, request))
    return response


@router.get("/auth/oidc/start", include_in_schema=True, status_code=302, response_class=RedirectResponse)
def oidc_start(request: Request, return_to: str | None = None, ctx: AppContext = Depends(get_ctx)) -> Response:
    """Begin a sign-in at the identity provider. The browser is sent there with a short-lived cookie that only
    this browser can bring back to the callback."""
    _sso_guard(ctx, request)
    try:
        url, binding = ctx.oidc.begin(return_to)
    except SsoFailed as failure:
        return _sso_failed(ctx, request, failure.reason)
    response = RedirectResponse(url, status_code=302)
    response.set_cookie(
        BINDING_COOKIE,
        binding,
        httponly=True,
        samesite="lax",
        path=SSO_COOKIE_PATH,
        secure=_secure(ctx, request),
        max_age=PENDING_SECONDS,
    )
    return response


@router.get("/auth/oidc/callback", status_code=302, response_class=RedirectResponse)
def oidc_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    ctx: AppContext = Depends(get_ctx),
) -> Response:
    """Finish a sign-in: check the state and the browser, exchange the code, validate the ID token, apply the
    provider's groups and start an eight-hour session."""
    _sso_guard(ctx, request)
    if error or not code or not state:
        return _sso_failed(ctx, request, "provider_error" if error else "missing_parameters")
    try:
        claims, destination = ctx.oidc.finish(code, state, request.cookies.get(BINDING_COOKIE))
        user = sign_in(ctx, claims)
        token, _ = ctx.accounts.create_session(
            user["id"], expected_auth_version=user["auth_version"], absolute_seconds=ctx.settings.oidc_session_seconds
        )
    except SsoFailed as failure:
        return _sso_failed(ctx, request, failure.reason)
    except InvalidCredentials:
        return _sso_failed(ctx, request, "disabled")
    audit.record(ctx, Actor.session(user["id"]), Action.AUTH_LOGIN)
    response = RedirectResponse(destination, status_code=302)
    _set_session_cookie(ctx, response, request, token, max_age=ctx.settings.oidc_session_seconds)
    response.delete_cookie(BINDING_COOKIE, path=SSO_COOKIE_PATH, secure=_secure(ctx, request))
    return response


SETUP_LINK_REQUESTS_PER_MINUTE = 20


def _setup_link_guard(ctx: AppContext, request: Request) -> None:
    """Rate-limit the public setup link routes per client address."""
    address = request.client.host if request.client else "local"
    if not ctx.rate_window.allow(("setup-link", address), SETUP_LINK_REQUESTS_PER_MINUTE):
        raise RateLimited("Too many attempts; try again in a minute.")


def _setup_link_failed(ctx: AppContext, token: str) -> None:
    """Record a failed use of a link, against the user it was issued for when the token matches one."""
    user_id = ctx.accounts.setup_link_user(token)
    target = Target(TargetType.USER, user_id) if user_id is not None else None
    audit.record(ctx, Actor.anonymous(), Action.SETUP_LINK_FAILED, target=target)


@router.get("/auth/setup-link/{token}", response_model=api.SetupLinkInfo)
def get_setup_link(token: str, request: Request, ctx: AppContext = Depends(get_ctx)) -> api.SetupLinkInfo:
    """What the setup page shows for a link: the username, and the team and role it grants. Anything else that is
    wrong with a link (unknown, used, replaced, disabled user) is the same 404."""
    _setup_link_guard(ctx, request)
    try:
        return api.SetupLinkInfo(**ctx.accounts.setup_link_info(token))
    except (NotFound, SetupLinkExpired):
        _setup_link_failed(ctx, token)
        raise


@router.post("/auth/setup-link/{token}", response_model=api.AuthSession)
def redeem_setup_link(
    token: str,
    body: api.SetupLinkRedeem,
    request: Request,
    response: Response,
    ctx: AppContext = Depends(get_ctx),
) -> api.AuthSession:
    """Choose a password with a setup link: the link is used up, the team and role it carries are granted, and the
    user is signed in with a new session. Of two concurrent uses exactly one succeeds."""
    _setup_link_guard(ctx, request)
    try:
        with _verify_sem:
            user, session_token, csrf, grant = ctx.accounts.redeem_setup_link(token, body.password)
    except (NotFound, SetupLinkExpired):
        _setup_link_failed(ctx, token)
        raise
    actor, target = Actor.session(user["id"]), Target(TargetType.USER, user["id"])
    team_id = grant["team_id"] if grant else None
    audit.record(ctx, actor, Action.SETUP_LINK_REDEEM, team_id=team_id, target=target)
    if grant:
        audit.record(ctx, actor, Action.MEMBERSHIP_SET, team_id=team_id, target=target)
    _set_session_cookie(ctx, response, request, session_token)
    return api.AuthSession(csrf=csrf, user=_me(ctx, user))


@router.post("/auth/logout", status_code=204)
def logout(
    request: Request, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(require_session)
) -> Response:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        ctx.accounts.revoke_session(token)
    audit.record(ctx, Actor.of(principal), Action.AUTH_LOGOUT)
    response = Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE, path="/", secure=request.url.scheme == "https" or ctx.settings.cookie_secure)
    return response


@router.post("/auth/password", status_code=204)
def change_password(
    body: api.PasswordChangeRequest,
    request: Request,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(require_session),
) -> Response:
    assert principal.user_id is not None  # a session principal always has a user
    ctx.accounts.change_password(principal.user_id, body.current_password, body.new_password)
    audit.record(
        ctx, Actor.of(principal), Action.AUTH_PASSWORD_CHANGE, target=Target(TargetType.USER, principal.user_id)
    )
    response = Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.get("/auth/me", response_model=api.Me)
def me(ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(require_session)) -> api.Me:
    """The signed-in user with their teams and roles."""
    assert principal.user_id is not None  # a session principal always has a user
    user = ctx.accounts.user(principal.user_id)
    assert user is not None  # the session resolved against this user a moment ago
    return _me(ctx, user)


@router.get("/auth/csrf", response_model=api.CsrfToken)
def csrf(principal: Principal = Depends(require_session)) -> api.CsrfToken:
    return api.CsrfToken(token=principal.csrf_secret or "")
