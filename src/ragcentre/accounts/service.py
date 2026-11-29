"""The single-account service: users, cookie sessions and named API keys.

All database access goes through ``ctx.db``. Session and key secrets are generated here and stored
only as SHA-256 hashes; the plaintext is returned exactly once to the caller (login/setup for a
session token, key creation for a key secret) and never written back.

Passwords are pure functions in :mod:`ragcentre.accounts.passwords`; this module keeps the
transactional, database-backed logic.
"""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypedDict

from ragcentre import timeutil
from ragcentre.accounts.passwords import (
    hash_password,
    normalize_username,
    validate_password,
    validate_username,
    verify_password,
)
from ragcentre.errors import Conflict, InvalidCredentials, NotFound, ValidationFailed
from ragcentre.hashing import new_id, sha256_text
from ragcentre.teams import clean_name, ensure_team, slugify
from ragcentre.timeutil import after, iso, now_iso

if TYPE_CHECKING:
    from ragcentre.context import AppContext

SESSION_COOKIE = "ragcentre_session"
KEY_LAST_USED_THROTTLE_SECONDS = 60
# ``last_seen_at`` is written at most this often per session, so a busy session does not write on every request.
SESSION_TOUCH_SECONDS = 60
# An ended session stays in the table this long, so its owner is told it ended instead of "sign in" out of nowhere.
SESSION_RETAIN_SECONDS = 24 * 3600


class SessionLookup(NamedTuple):
    """The outcome of resolving a session cookie. ``problem`` is set only for a session the server knows:
    one past its idle or absolute limit, or one whose user was disabled. An unknown token has neither."""

    session: dict[str, Any] | None
    problem: Literal["expired", "disabled"] | None = None


class AccountIdentity(TypedDict):
    id: str
    username: str
    display_name: str
    is_platform_admin: bool
    auth_version: int


_dummy_hash: str | None = None


def _dummy_verify(password: str) -> None:
    """Burn the same Argon2 time as a real verification for unknown users, so login timing does not
    reveal whether a username exists."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password("ragcentre-login-timing-equalizer")
    verify_password(_dummy_hash, password)


class Accounts:
    """Account, session and API-key operations, backed by the app context's database."""

    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx

    # ---- users ---------------------------------------------------------------------------------

    def has_accounts(self) -> bool:
        return self.ctx.db.scalar("SELECT 1 FROM users LIMIT 1") is not None

    def account(self) -> dict[str, Any] | None:
        row = self.ctx.db.one("SELECT * FROM users ORDER BY rowid LIMIT 1")
        return dict(row) if row is not None else None

    def user(self, user_id: str) -> dict[str, Any] | None:
        row = self.ctx.db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        return dict(row) if row is not None else None

    def create_account(
        self, username: str, display_name: str, password: str, *, team_name: str | None = None
    ) -> AccountIdentity:
        """Create the single account and its credential, transactionally. Raises ``Conflict`` if an
        account already exists (there is no second account in this slice). With ``team_name`` the
        first team is created in the same transaction; a team whose slug already exists is reused."""
        username = validate_username(username)
        validate_password(password)
        if team_name is not None:
            clean_name(team_name)
            slugify(team_name)
        password_hash = hash_password(password)
        user_id = new_id()
        now = now_iso()
        with self.ctx.db.write() as conn:
            if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None:
                raise Conflict("An account already exists.")
            conn.execute(
                "INSERT INTO users (id, username, display_name, status, is_platform_admin, auth_version, "
                "created_at, updated_at) VALUES (?, ?, ?, 'active', 1, 0, ?, ?)",
                (user_id, username, display_name.strip(), now, now),
            )
            conn.execute(
                "INSERT INTO local_credentials (user_id, password_hash, password_changed_at) VALUES (?, ?, ?)",
                (user_id, password_hash, now),
            )
            if team_name is not None:
                ensure_team(conn, team_name)
        return {
            "id": user_id,
            "username": username,
            "display_name": display_name.strip(),
            "is_platform_admin": True,
            "auth_version": 0,
        }

    def verify_login(self, username: str, password: str) -> AccountIdentity | None:
        """Verify a consistent credential/version snapshot without holding a transaction while hashing.

        Session issuance must revalidate this version: the password may change during verification.
        """
        row = self.ctx.db.one(
            "SELECT u.*, c.password_hash FROM users u JOIN local_credentials c ON c.user_id = u.id "
            "WHERE u.username = ?",
            (normalize_username(username),),
        )
        if row is None:
            _dummy_verify(password)
            return None
        if not verify_password(row["password_hash"], password) or row["status"] != "active":
            return None
        return {
            "id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "is_platform_admin": bool(row["is_platform_admin"]),
            "auth_version": row["auth_version"],
        }

    def change_password(self, user_id: str, current_password: str, new_password: str) -> None:
        cred = self.ctx.db.one(
            "SELECT c.password_hash, u.auth_version FROM local_credentials c JOIN users u ON u.id = c.user_id "
            "WHERE c.user_id = ?",
            (user_id,),
        )
        if cred is None:
            raise NotFound("Account credential not found.")
        if not verify_password(cred["password_hash"], current_password):
            raise ValidationFailed("The current password is wrong.")
        self.reset_password(user_id, new_password, expected_auth_version=cred["auth_version"])

    def reset_password(self, user_id: str, new_password: str, *, expected_auth_version: int | None = None) -> None:
        """Replace credentials and revoke sessions atomically.

        Browser changes must still match the verified version. Operator recovery intentionally
        replaces the current credential without requiring the old password/version.
        """
        validate_password(new_password)
        new_hash = hash_password(new_password)
        now = now_iso()
        with self.ctx.db.write() as conn:
            user = conn.execute("SELECT status, auth_version FROM users WHERE id = ?", (user_id,)).fetchone()
            if user is None:
                raise NotFound("Account not found.")
            if expected_auth_version is not None and (
                user["status"] != "active" or user["auth_version"] != expected_auth_version
            ):
                raise InvalidCredentials("Credentials changed; sign in again.")
            if conn.execute("SELECT 1 FROM local_credentials WHERE user_id = ?", (user_id,)).fetchone() is None:
                raise NotFound("Account credential not found.")
            conn.execute(
                "UPDATE local_credentials SET password_hash = ?, password_changed_at = ? WHERE user_id = ?",
                (new_hash, now, user_id),
            )
            conn.execute(
                "UPDATE users SET auth_version = auth_version + 1, updated_at = ? WHERE id = ?", (now, user_id)
            )
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))

    # ---- sessions ------------------------------------------------------------------------------

    def create_session(self, user_id: str, *, expected_auth_version: int) -> tuple[str, str]:
        """Issue a session only while the verified credential version is still current and active."""
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        settings = self.ctx.settings
        start = timeutil.utcnow()
        now = now_iso()
        with self.ctx.db.write() as conn:
            user = conn.execute("SELECT status, auth_version FROM users WHERE id = ?", (user_id,)).fetchone()
            if user is None or user["status"] != "active" or user["auth_version"] != expected_auth_version:
                raise InvalidCredentials("Wrong username or password.")
            # Sessions that ended a while ago are of no use to anyone: drop them while the write lock is held.
            conn.execute(
                "DELETE FROM user_sessions WHERE expires_at < ? OR last_seen_at < ?",
                (
                    after(-SESSION_RETAIN_SECONDS, start),
                    after(-(settings.session_idle_seconds + SESSION_RETAIN_SECONDS), start),
                ),
            )
            conn.execute(
                "INSERT INTO user_sessions (id, user_id, token_hash, auth_version, csrf_secret, created_at, "
                "last_seen_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_id(),
                    user_id,
                    sha256_text(token),
                    expected_auth_version,
                    csrf,
                    now,
                    now,
                    after(settings.session_absolute_seconds, start),
                ),
            )
        return token, csrf

    def resolve_session(self, token: str) -> SessionLookup:
        """Resolve a session from its raw token, applying its idle and absolute limits.

        An unknown token, or one whose ``auth_version`` no longer matches the user's (a password change
        invalidates sessions), is just ``SessionLookup(None)``. A known session past a limit is ``expired``
        and one whose user was disabled is ``disabled``. A live session's ``last_seen_at`` moves forward at
        most once every ``SESSION_TOUCH_SECONDS``: the idle limit is therefore exact to about a minute.
        """
        row = self.ctx.db.one(
            "SELECT s.id, s.user_id, s.csrf_secret, s.auth_version, s.last_seen_at, s.expires_at, u.status, "
            "u.is_platform_admin, u.auth_version AS user_auth_version "
            "FROM user_sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
            (sha256_text(token),),
        )
        if row is None or row["auth_version"] != row["user_auth_version"]:
            return SessionLookup(None)
        now = timeutil.utcnow()
        if row["expires_at"] <= iso(now) or row["last_seen_at"] < after(-self.ctx.settings.session_idle_seconds, now):
            return SessionLookup(None, "expired")
        if row["status"] != "active":
            return SessionLookup(None, "disabled")
        if row["last_seen_at"] < after(-SESSION_TOUCH_SECONDS, now):
            self.ctx.db.execute("UPDATE user_sessions SET last_seen_at = ? WHERE id = ?", (iso(now), row["id"]))
        return SessionLookup(
            {
                "user_id": row["user_id"],
                "csrf_secret": row["csrf_secret"],
                "session_id": row["id"],
                "is_platform_admin": bool(row["is_platform_admin"]),
            }
        )

    def session_for(self, token: str) -> dict[str, Any] | None:
        """A live session from its raw token, or ``None`` when it is unknown, ended or its user is disabled."""
        return self.resolve_session(token).session

    def revoke_session(self, token: str) -> None:
        self.ctx.db.execute("DELETE FROM user_sessions WHERE token_hash = ?", (sha256_text(token),))

    # ---- API keys ------------------------------------------------------------------------------

    def create_key(
        self, name: str, scope: str, *, team_id: str, created_by_user_id: str | None = None
    ) -> dict[str, Any]:
        """Mint a key pinned to a team. Every key belongs to a team; one without is refused everywhere."""
        name = name.strip()
        if not name:
            raise ValidationFailed("Give the key a name.")
        if scope not in ("read", "full"):
            raise ValidationFailed("Key scope must be 'read' or 'full'.")
        secret = secrets.token_urlsafe(32)
        key_id = new_id()
        now = now_iso()
        with self.ctx.db.write() as conn:
            conn.execute(
                "INSERT INTO api_keys (id, name, scope, token_hash, team_id, created_by_user_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key_id, name, scope, sha256_text(secret), team_id, created_by_user_id, now),
            )
        return {"id": key_id, "name": name, "scope": scope, "key": secret, "created_at": now, "last_used_at": None}

    def list_keys(self, team_id: str) -> list[dict[str, Any]]:
        rows = self.ctx.db.all(
            "SELECT id, name, scope, created_at, last_used_at FROM api_keys WHERE team_id = ? ORDER BY rowid",
            (team_id,),
        )
        return [dict(r) for r in rows]

    def get_key(self, key_id: str) -> dict[str, Any] | None:
        row = self.ctx.db.one("SELECT id, name, scope, team_id FROM api_keys WHERE id = ?", (key_id,))
        return dict(row) if row is not None else None

    def revoke_key(self, key_id: str) -> bool:
        with self.ctx.db.write() as conn:
            cur = conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
            return cur.rowcount > 0

    def key_for(self, secret: str) -> dict[str, Any] | None:
        row = self.ctx.db.one("SELECT id, scope, team_id FROM api_keys WHERE token_hash = ?", (sha256_text(secret),))
        if row is None:
            return None
        self._touch_key(row["id"])
        return {"id": row["id"], "scope": row["scope"], "team_id": row["team_id"]}

    def _touch_key(self, key_id: str) -> None:
        """Record use at most once a minute, so a busy key doesn't write on every request."""
        self.ctx.db.execute(
            "UPDATE api_keys SET last_used_at = ? WHERE id = ? AND (last_used_at IS NULL OR last_used_at < ?)",
            (now_iso(), key_id, after(-KEY_LAST_USED_THROTTLE_SECONDS)),
        )
