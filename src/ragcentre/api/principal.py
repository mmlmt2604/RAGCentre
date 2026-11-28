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
from typing import Final, Literal
from urllib.parse import urlsplit

from starlette.datastructures import Headers

from ragcentre.accounts import SESSION_COOKIE
from ragcentre.context import AppContext

Kind = Literal["session", "key", "admin_token", "none"]
Scope = Literal["full", "read", "none"]

FULL: Final = "full"
READ: Final = "read"
NONE: Final = "none"


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is calling and what scope the credential grants.

    ``scope`` is the credential's reach (a read key is ``read``, an anonymous caller is ``none``).
    ``team_id`` and ``platform_admin`` are reserved for team support and are unset for every
    principal today.
    """

    kind: Kind
    scope: Scope
    user_id: str | None = None
    key_id: str | None = None
    team_id: str | None = None
    platform_admin: bool = False
    csrf_secret: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (self.kind == "none") != (self.scope == NONE):
            raise ValueError("an anonymous principal, and only an anonymous one, has scope 'none'")
        if self.kind == "session" and (self.user_id is None or self.csrf_secret is None):
            raise ValueError("a session principal needs a user id and a CSRF secret")
        if self.kind == "key" and self.key_id is None:
            raise ValueError("a key principal needs a key id")


ANONYMOUS: Final = Principal(kind="none", scope=NONE)


# The read-scope allowlist from docs/plans/agent-access.md §6. A read key can list/read corpora,
# documents and pipeline status, and query; everything else is 403 read_only_token. Route templates
# are compiled to regexes because the guard runs before routing and only sees the concrete path.
_READ_ALLOWED: list[tuple[str, re.Pattern[str]]] = [
    ("GET", re.compile(r"^/v1/health$")),
    ("GET", re.compile(r"^/v1/auth/whoami$")),
    ("GET", re.compile(r"^/v1/corpora$")),
    ("GET", re.compile(r"^/v1/corpora/[^/]+$")),
    ("GET", re.compile(r"^/v1/corpora/[^/]+/documents$")),
    ("GET", re.compile(r"^/v1/corpora/[^/]+/pipelines$")),
    ("GET", re.compile(r"^/v1/documents/[^/]+$")),
    ("GET", re.compile(r"^/v1/documents/[^/]+/chunks$")),
    ("GET", re.compile(r"^/v1/documents/[^/]+/content$")),
    ("GET", re.compile(r"^/v1/documents/[^/]+/parsed$")),
    ("GET", re.compile(r"^/v1/documents/[^/]+/outline$")),
    ("GET", re.compile(r"^/v1/chunks/[^/]+$")),
    ("GET", re.compile(r"^/v1/pipelines/[^/]+/status$")),
    ("POST", re.compile(r"^/v1/corpora/[^/]+/query$")),
]


def read_scope_allows(method: str, path: str) -> bool:
    return any(m == method and pattern.match(path) for m, pattern in _READ_ALLOWED)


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
    api_token = ctx.settings.api_token
    auth = headers.get("authorization", "")
    if auth:
        scheme, _, supplied = auth.partition(" ")
        if scheme.lower() == "bearer" and supplied.strip():
            if api_token is not None and hmac.compare_digest(supplied.strip().encode(), api_token.encode()):
                return Principal(kind="admin_token", scope=FULL)
            key = ctx.accounts.key_for(supplied.strip())
            if key is not None:
                return Principal(kind="key", scope=READ if key["scope"] == READ else FULL, key_id=key["id"])
        # An invalid bearer is anonymous; it must not fall back to a cookie.
        return ANONYMOUS
    token = _session_token(headers)
    if token is not None:
        session = ctx.accounts.session_for(token)
        if session is not None:
            return Principal(kind="session", scope=FULL, user_id=session["user_id"], csrf_secret=session["csrf_secret"])
    return ANONYMOUS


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
