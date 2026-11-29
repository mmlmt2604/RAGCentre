"""Principal resolution for the request guard.

The guard authenticates before routing, so these helpers see only the raw ASGI scope and headers.
The result is a frozen :class:`Principal`; handlers read it through ``get_principal``. What each route
requires of it lives in :mod:`ragcentre.api.policy`.
"""

from __future__ import annotations

import hmac
import ipaddress
import re
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from starlette.datastructures import Headers

from ragcentre.accounts import SESSION_COOKIE
from ragcentre.context import AppContext
from ragcentre.teams import memberships_of

Kind = Literal["session", "key", "none"]
Scope = Literal["full", "read", "none"]

FULL: Final = "full"
READ: Final = "read"
NONE: Final = "none"


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is calling and the widest scope the credential can reach.

    ``scope`` is ``none`` for an anonymous caller and ``read`` for a read key. A session's scope comes
    from its roles: ``full`` for an administrator or anyone who is an editor or owner somewhere, else
    ``read``. It is a ceiling for reporting; what a call may do in one team is decided per request by
    :mod:`ragcentre.api.authz` from the database. ``team_id`` is a key's team and is unset for a session.
    The principal carries identity only: no role or capability lives on it, so nothing cached can outlast
    a removal or a demotion.

    ``request_cache`` is scratch space for this one request (the guard and ``authz`` share what they
    already looked up). It is not part of the principal's identity.
    """

    kind: Kind
    scope: Scope
    user_id: str | None = None
    key_id: str | None = None
    team_id: str | None = None
    platform_admin: bool = False
    csrf_secret: str | None = field(default=None, repr=False)
    request_cache: dict[str, Any] = field(default_factory=dict, init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        if (self.kind == "none") != (self.scope == NONE):
            raise ValueError("an anonymous principal, and only an anonymous one, has scope 'none'")
        if self.kind == "session" and (self.user_id is None or self.csrf_secret is None):
            raise ValueError("a session principal needs a user id and a CSRF secret")
        if self.kind == "key" and self.key_id is None:
            raise ValueError("a key principal needs a key id")


def anonymous() -> Principal:
    """A new anonymous principal. Each request needs its own: the principal holds that request's cache."""
    return Principal(kind="none", scope=NONE)


def _session_token(headers: Headers) -> str | None:
    raw = headers.get("cookie")
    if not raw:
        return None
    cookie = SimpleCookie()
    try:
        cookie.load(raw)
    except Exception:  # pragma: no cover - malformed cookie header
        return None
    morsel = cookie.get(SESSION_COOKIE)
    return morsel.value if morsel is not None else None


def resolve_principal(ctx: AppContext, headers: Headers) -> Principal:
    """Resolve a request to a principal. Bearer credentials win over the session cookie, and an
    invalid bearer never falls back to a cookie."""
    auth = headers.get("authorization", "")
    if auth:
        scheme, _, supplied = auth.partition(" ")
        if scheme.lower() == "bearer" and supplied.strip():
            key = ctx.accounts.key_for(supplied.strip())
            if key is not None:
                principal = Principal(
                    kind="key",
                    scope=READ if key["scope"] == READ else FULL,
                    key_id=key["id"],
                    team_id=key["team_id"],
                    user_id=key["created_by_user_id"],
                )
                principal.request_cache["key"] = key
                return principal
        # An invalid bearer is anonymous; it must not fall back to a cookie.
        return anonymous()
    token = _session_token(headers)
    if token is not None:
        lookup = ctx.accounts.resolve_session(token)
        session = lookup.session
        if session is not None:
            admin = session["is_platform_admin"]
            memberships = {} if admin else memberships_of(ctx.db, session["user_id"])
            editing = any(m["role"] != "viewer" for m in memberships.values())
            principal = Principal(
                kind="session",
                scope=FULL if admin or editing else READ,
                user_id=session["user_id"],
                platform_admin=admin,
                csrf_secret=session["csrf_secret"],
            )
            principal.request_cache["memberships"] = memberships
            return principal
        # A session the server knows but will not honour: the guard says why instead of "sign in".
        guest = anonymous()
        if lookup.problem is not None:
            guest.request_cache["session_problem"] = lookup.problem
        return guest
    return anonymous()


def _origin(value: str) -> tuple[str, str, int] | None:
    """Parse a serialized HTTP origin without accepting URL-parser repairs."""
    if not value or any(ord(char) <= 32 for char in value) or "\\" in value:
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or parsed.path or "?" in value or "#" in value:
            return None
        if not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[A-Za-z0-9._-]+)(?::[0-9]+)?", parsed.netloc):
            return None
        host = parsed.hostname
        if not host:
            return None
        if ":" in host:
            host = ipaddress.IPv6Address(host).compressed
        port = parsed.port
        return parsed.scheme, host.lower(), port if port is not None else (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None


def csrf_valid(headers: Headers, principal: Principal, *, scheme: str) -> bool:
    """Check the session secret and any Origin against the effective ASGI request origin.

    Proxy trust belongs to the server's proxy middleware; raw forwarding headers are ignored here.
    Non-browser clients may omit Origin, but a present Origin must be a single valid match.
    """
    supplied = headers.get("x-ragcentre-csrf", "")
    secret = principal.csrf_secret or ""
    if not supplied or not secret or not hmac.compare_digest(supplied.encode(), secret.encode()):
        return False
    origins = headers.getlist("origin")
    if not origins:
        return True
    hosts = headers.getlist("host")
    if len(origins) != 1 or len(hosts) != 1:
        return False
    origin = _origin(origins[0])
    target = _origin(f"{scheme}://{hosts[0]}")
    return origin is not None and target is not None and origin == target
