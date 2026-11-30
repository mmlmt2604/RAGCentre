"""Single sign-on through an OpenID Connect provider (authorization code flow with PKCE).

A person is known by the pair (issuer, subject), never by email or username. ``state``, ``nonce`` and the PKCE
verifier are kept here for ten minutes and bound to the browser that started the sign-in by a cookie, so a
callback is accepted once, and only from that browser. Discovery, JWKS and token requests use the context's
HTTP client, which applies the platform egress allowlist. The ID token is checked by ``joserfc``: signature,
issuer, audience, expiry and nonce.

Every failure surfaces as :class:`SsoFailed`, whose ``reason`` is a fixed code for logs and tests; the person
signing in is told nothing more than that sign-in did not work.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit

import httpx
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from ragcentre import audit
from ragcentre.accounts.passwords import USERNAME_RE
from ragcentre.audit import Action, Actor, Target, TargetType
from ragcentre.hashing import new_id
from ragcentre.teams import end_access, sync_idp_memberships
from ragcentre.timeutil import now_iso

if TYPE_CHECKING:
    from ragcentre.context import AppContext

log = logging.getLogger("ragcentre.oidc")

BINDING_COOKIE = "ragcentre_sso"
PENDING_SECONDS = 600
MAX_PENDING = 2000
DISCOVERY_SECONDS = 3600
JWKS_REFRESH_SECONDS = 60
CLOCK_SKEW_SECONDS = 60
ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
MAX_RESPONSE_BYTES = 1024 * 1024


class SsoFailed(Exception):
    """Sign-in through the provider did not work. ``reason`` is a fixed code; it is never shown to the person."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Claims:
    issuer: str
    subject: str
    groups: list[str] | None  # None: the provider did not send the claim (overage), which is not "no groups"
    username: str | None
    display_name: str | None


@dataclass(frozen=True, slots=True)
class _Pending:
    nonce: str
    verifier: str
    binding_hash: str
    return_to: str
    expires: float


def safe_return_path(raw: str | None) -> str:
    """A local path to return to after signing in; anything that could leave this site becomes ``/``."""
    if not raw or not raw.startswith("/") or raw.startswith(("//", "/\\")) or "\\" in raw or "\n" in raw or "\r" in raw:
        return "/"
    parts = urlsplit(raw)
    return raw if not parts.scheme and not parts.netloc else "/"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class OidcClient:
    def __init__(self, ctx: AppContext, *, clock: Any = time.time) -> None:
        self.ctx = ctx
        self.clock = clock
        self._lock = threading.Lock()
        self._pending: OrderedDict[str, _Pending] = OrderedDict()
        self._discovery: tuple[float, dict[str, Any]] | None = None
        self._keys: tuple[float, KeySet] | None = None

    # ---- the provider ----------------------------------------------------------------------------

    def _get_json(self, url: str) -> dict[str, Any]:
        try:
            with self.ctx.http_client_factory(timeout=10.0) as client:
                response = client.get(url, headers={"Accept": "application/json"})
        except httpx.HTTPError:
            raise SsoFailed("provider_unreachable") from None
        return self._json(response)

    @staticmethod
    def _json(response: httpx.Response) -> dict[str, Any]:
        if response.status_code != 200 or len(response.content) > MAX_RESPONSE_BYTES:
            raise SsoFailed("provider_refused")
        try:
            body = response.json()
        except ValueError:
            raise SsoFailed("provider_malformed") from None
        if not isinstance(body, dict):
            raise SsoFailed("provider_malformed")
        return body

    def discovery(self) -> dict[str, Any]:
        issuer = self.ctx.settings.oidc_issuer
        assert issuer is not None
        now = self.clock()
        cached = self._discovery
        if cached is not None and now - cached[0] < DISCOVERY_SECONDS:
            return cached[1]
        doc = self._get_json(issuer.rstrip("/") + "/.well-known/openid-configuration")
        if doc.get("issuer") != issuer:
            raise SsoFailed("issuer_mismatch")
        for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            value = doc.get(field)
            if not isinstance(value, str) or urlsplit(value).scheme not in ("http", "https"):
                raise SsoFailed("provider_malformed")
        self._discovery = (now, doc)
        return doc

    def _key_set(self, *, refresh: bool = False) -> KeySet:
        now = self.clock()
        cached = self._keys
        if cached is not None and not (refresh and now - cached[0] >= JWKS_REFRESH_SECONDS):
            return cached[1]
        jwks = self._get_json(self.discovery()["jwks_uri"])
        try:
            keys = KeySet.import_key_set(jwks)  # type: ignore[arg-type]
        except (JoseError, ValueError, KeyError, TypeError):
            raise SsoFailed("jwks_malformed") from None
        self._keys = (now, keys)
        return keys

    # ---- starting a sign-in ----------------------------------------------------------------------

    def begin(self, return_to: str | None) -> tuple[str, str]:
        """The provider URL to send the browser to, and the value of the cookie that binds it to this sign-in."""
        settings = self.ctx.settings
        doc = self.discovery()
        state, nonce, verifier, binding = (secrets.token_urlsafe(32) for _ in range(4))
        now = self.clock()
        with self._lock:
            while self._pending and (
                len(self._pending) >= MAX_PENDING or next(iter(self._pending.values())).expires <= now
            ):
                self._pending.popitem(last=False)
            self._pending[state] = _Pending(
                nonce, verifier, _hash(binding), safe_return_path(return_to), now + PENDING_SECONDS
            )
        query = urlencode(
            {
                "response_type": "code",
                "client_id": settings.oidc_client_id,
                "redirect_uri": settings.oidc_redirect_uri,
                "scope": settings.oidc_scopes,
                "state": state,
                "nonce": nonce,
                "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
                "code_challenge_method": "S256",
            }
        )
        endpoint: str = doc["authorization_endpoint"]
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}", binding

    # ---- finishing it ----------------------------------------------------------------------------

    def finish(self, code: str, state: str, binding: str | None) -> tuple[Claims, str]:
        """Check the callback and return the signed-in person's claims and where to go next. The state is spent
        whether or not the rest succeeds."""
        with self._lock:
            pending = self._pending.pop(state, None)
        if pending is None or pending.expires <= self.clock():
            raise SsoFailed("unknown_state")
        if not binding or not hmac.compare_digest(_hash(binding), pending.binding_hash):
            raise SsoFailed("wrong_browser")
        id_token = self._exchange(code, pending.verifier)
        return self.validate(id_token, pending.nonce), pending.return_to

    def _exchange(self, code: str, verifier: str) -> str:
        settings = self.ctx.settings
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.oidc_redirect_uri,
            "client_id": settings.oidc_client_id,
            "code_verifier": verifier,
        }
        if settings.oidc_client_secret:
            form["client_secret"] = settings.oidc_client_secret
        try:
            with self.ctx.http_client_factory(timeout=10.0) as client:
                response = client.post(
                    self.discovery()["token_endpoint"], data=form, headers={"Accept": "application/json"}
                )
        except httpx.HTTPError:
            raise SsoFailed("provider_unreachable") from None
        token = self._json(response).get("id_token")
        if not isinstance(token, str) or not token:
            raise SsoFailed("no_id_token")
        return token

    def validate(self, id_token: str, nonce: str) -> Claims:
        settings = self.ctx.settings
        issuer, client_id = settings.oidc_issuer, settings.oidc_client_id
        assert issuer is not None and client_id is not None
        try:
            try:
                token = jwt.decode(id_token, self._key_set(), algorithms=list(ALGORITHMS))
            except JoseError:
                # A provider rotates its keys: look again, at most once a minute, before giving up on the token.
                token = jwt.decode(id_token, self._key_set(refresh=True), algorithms=list(ALGORITHMS))
            registry = jwt.JWTClaimsRegistry(
                now=int(self.clock()),
                leeway=CLOCK_SKEW_SECONDS,
                iss={"essential": True, "value": issuer},
                aud={"essential": True, "value": client_id},
                sub={"essential": True},
                exp={"essential": True},
                nonce={"essential": True, "value": nonce},
            )
            registry.validate(token.claims)
        except (JoseError, ValueError, KeyError, TypeError):
            raise SsoFailed("bad_id_token") from None
        claims = token.claims
        audience = claims["aud"]
        if isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != client_id:
            raise SsoFailed("bad_id_token")
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject or len(subject) > 255:
            raise SsoFailed("bad_id_token")
        groups = claims.get(settings.oidc_groups_claim)
        if isinstance(groups, str):
            groups = [groups]
        if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
            groups = None
        username = claims.get("preferred_username") or str(claims.get("email", "")).partition("@")[0] or None
        name = claims.get("name")
        return Claims(
            issuer=issuer,
            subject=subject,
            groups=groups,
            username=username if isinstance(username, str) else None,
            display_name=name if isinstance(name, str) else None,
        )


# ---- turning a verified identity into a user ------------------------------------------------------


def _username_for(claims: Claims, attempt: int) -> str:
    base = "".join(c if c.isalnum() or c in "._-" else "-" for c in (claims.username or "").lower())
    base = base.lstrip("._-")[:56]
    if not USERNAME_RE.match(base):
        base = "sso"
    return base if attempt == 0 else f"{base}-{secrets.token_hex(2)}"[:64]


def _find_or_create(conn: sqlite3.Connection, claims: Claims) -> str:
    """The user for (issuer, subject). A new identity always gets a new user: an existing user with the same
    name or email is somebody else until an administrator says otherwise."""
    row = conn.execute(
        "SELECT user_id FROM user_identities WHERE issuer = ? AND subject = ?", (claims.issuer, claims.subject)
    ).fetchone()
    if row is not None:
        return str(row["user_id"])
    user_id, now = new_id(), now_iso()
    for attempt in range(5):
        try:
            conn.execute(
                "INSERT INTO users (id, username, display_name, status, is_platform_admin, auth_version, "
                "created_at, updated_at) VALUES (?, ?, ?, 'active', 0, 0, ?, ?)",
                (user_id, _username_for(claims, attempt), (claims.display_name or "").strip()[:120], now, now),
            )
            break
        except sqlite3.IntegrityError:
            continue
    else:
        raise SsoFailed("no_username")
    conn.execute(
        "INSERT INTO user_identities (issuer, subject, user_id, created_at) VALUES (?, ?, ?, ?)",
        (claims.issuer, claims.subject, user_id, now),
    )
    return user_id


def sign_in(ctx: AppContext, claims: Claims) -> dict[str, Any]:
    """Find or create the user for a verified identity, apply the provider's groups and return the user row.

    With no groups claim nothing about access changes and ``auth.groups_unavailable`` is recorded. Otherwise
    platform administrator follows the admin group (when one is configured), and ``idp`` memberships follow the
    mapped groups; ``local`` memberships are never touched.
    """
    admin_group = ctx.settings.oidc_admin_group
    changes: list[tuple[str, str]] = []
    admin_change: str | None = None
    with ctx.db.write() as conn:
        user_id = _find_or_create(conn, claims)
        user = conn.execute("SELECT status, is_platform_admin FROM users WHERE id = ?", (user_id,)).fetchone()
        if user["status"] != "active":
            raise SsoFailed("disabled")
        if claims.groups is not None:
            wants_admin = admin_group is not None and admin_group in claims.groups
            if admin_group is not None and wants_admin != bool(user["is_platform_admin"]):
                conn.execute(
                    "UPDATE users SET is_platform_admin = ?, updated_at = ? WHERE id = ?",
                    (int(wants_admin), now_iso(), user_id),
                )
                if not wants_admin:
                    end_access(conn, user_id, sessions=True)
                admin_change = "grant" if wants_admin else "clear"
            changes = sync_idp_memberships(conn, user_id, claims.groups)
        result = dict(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())
    actor, target = Actor.session(user_id), Target(TargetType.USER, user_id)
    if claims.groups is None:
        audit.record(ctx, actor, Action.AUTH_GROUPS_UNAVAILABLE, target=target)
    if admin_change is not None:
        audit.record(ctx, actor, Action.USER_UPDATE, target=target)
    for change, team_id in changes:
        action = Action.MEMBERSHIP_SET if change == "set" else Action.MEMBERSHIP_REMOVE
        audit.record(ctx, actor, action, team_id=team_id, target=target)
    return result
