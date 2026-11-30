"""The single-account service: users, cookie sessions and named API keys.

All database access goes through ``ctx.db``. Session and key secrets are generated here and stored
only as SHA-256 hashes; the plaintext is returned exactly once to the caller (login/setup for a
session token, key creation for a key secret) and never written back.

Passwords are pure functions in :mod:`ragcentre.accounts.passwords`; this module keeps the
transactional, database-backed logic.
"""

from __future__ import annotations

import secrets
import sqlite3
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypedDict

from ragcentre import timeutil
from ragcentre.accounts.passwords import (
    hash_password,
    normalize_username,
    validate_password,
    validate_username,
    verify_password,
)
from ragcentre.api.capabilities import highest_role
from ragcentre.errors import (
    Conflict,
    Forbidden,
    InvalidCredentials,
    NotFound,
    SetupLinkExpired,
    TeamArchived,
    ValidationFailed,
)
from ragcentre.hashing import new_id, sha256_text
from ragcentre.teams import ROLES, clean_name, end_access, ensure_team, find_team, slugify
from ragcentre.timeutil import after, iso, now_iso, parse_iso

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


_BAD_LINK = "This setup link is not valid. Ask an administrator for a new one."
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
        """Create the first account (a platform administrator) and its credential, transactionally. Raises
        ``Conflict`` if an account already exists; other people are made with ``/users``. With ``team_name``
        the first team is created in the same transaction; a team whose slug already exists is reused."""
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

    def local_login_off(self) -> bool:
        """Passwords are switched off for everyone but local platform administrators. The setting only counts while
        an administrator who signs in through the identity provider and a local one both exist, so switching it off
        cannot leave nobody able to get in."""
        if self.ctx.settings.local_login_enabled:
            return False
        provider_admin = (
            "SELECT 1 FROM users u WHERE u.status = 'active' AND u.is_platform_admin = 1 "
            "AND EXISTS (SELECT 1 FROM user_identities i WHERE i.user_id = u.id)"
        )
        local_admin = (
            "SELECT 1 FROM users u WHERE u.status = 'active' AND u.is_platform_admin = 1 "
            "AND EXISTS (SELECT 1 FROM local_credentials c WHERE c.user_id = u.id) "
            "AND NOT EXISTS (SELECT 1 FROM user_identities i WHERE i.user_id = u.id)"
        )
        return self.ctx.db.scalar(provider_admin) is not None and self.ctx.db.scalar(local_admin) is not None

    def may_use_password(self, user_id: str) -> bool:
        """A password sign-in is allowed: always while passwords are on, else only for a local platform administrator."""
        if not self.local_login_off():
            return True
        return (
            self.ctx.db.scalar(
                "SELECT 1 FROM users u WHERE u.id = ? AND u.is_platform_admin = 1 "
                "AND NOT EXISTS (SELECT 1 FROM user_identities i WHERE i.user_id = u.id)",
                (user_id,),
            )
            is not None
        )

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

    # ---- more users and their setup links ---------------------------------------------------------

    def create_user(
        self,
        username: str,
        display_name: str,
        *,
        team_id: str | None = None,
        role: str | None = None,
        is_platform_admin: bool = False,
        created_by: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Create a user with no password and the one-time setup link that lets them choose one.

        Returns the user and the link (``token`` is shown only here, ``expires_at``). The caller has already
        decided that this actor may create users: only platform administrators may, and only they may make
        another one. A team and role go together, and an administrator holds no memberships.
        """
        username = validate_username(username)
        if (team_id is None) != (role is None):
            raise ValidationFailed("Give both a team and a role, or neither.")
        if role is not None and role not in ROLES:
            raise ValidationFailed("A role is 'viewer', 'editor' or 'owner'.")
        if is_platform_admin and team_id is not None:
            raise ValidationFailed("A platform administrator reaches every team and holds no membership.")
        user_id = new_id()
        now = now_iso()
        with self.ctx.db.write() as conn:
            if team_id is not None and conn.execute("SELECT 1 FROM teams WHERE id = ?", (team_id,)).fetchone() is None:
                raise NotFound(f"Team {team_id} was not found.")
            try:
                conn.execute(
                    "INSERT INTO users (id, username, display_name, status, is_platform_admin, auth_version, "
                    "created_at, updated_at) VALUES (?, ?, ?, 'active', ?, 0, ?, ?)",
                    (user_id, username, display_name.strip(), int(is_platform_admin), now, now),
                )
            except sqlite3.IntegrityError:
                raise Conflict("That username is taken.") from None
            link = self._issue_setup_link(conn, user_id, team_id, role, created_by)
        user = self.user(user_id)
        assert user is not None
        return user, link

    def _issue_setup_link(
        self, conn: sqlite3.Connection, user_id: str, team_id: str | None, role: str | None, created_by: str | None
    ) -> dict[str, str]:
        """Replace the user's unused links with one new link. The token is returned once and never stored."""
        token = secrets.token_urlsafe(32)
        now = now_iso()
        expires_at = after(self.ctx.settings.setup_link_hours * 3600)
        conn.execute("DELETE FROM user_setup_links WHERE user_id = ? AND used_at IS NULL", (user_id,))
        conn.execute(
            "INSERT INTO user_setup_links (id, user_id, token_hash, team_id, role, expires_at, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (new_id(), user_id, sha256_text(token), team_id, role, expires_at, created_by, now),
        )
        return {"token": token, "expires_at": expires_at}

    def reissue_setup_link(
        self,
        user_id: str,
        *,
        team_id: str | None = None,
        role: str | None = None,
        created_by: str | None = None,
    ) -> dict[str, str]:
        """A new setup link for an existing user, replacing the unused one. Without a team and role the new link
        carries the grant of the one it replaces. Redeeming it sets the user's password, so it also resets one."""
        if (team_id is None) != (role is None):
            raise ValidationFailed("Give both a team and a role, or neither.")
        if role is not None and role not in ROLES:
            raise ValidationFailed("A role is 'viewer', 'editor' or 'owner'.")
        with self.ctx.db.write() as conn:
            user = conn.execute("SELECT status, is_platform_admin FROM users WHERE id = ?", (user_id,)).fetchone()
            if user is None:
                raise NotFound(f"User {user_id} was not found.")
            if user["status"] != "active":
                raise Conflict("This account is disabled. Enable it before issuing a setup link.")
            if team_id is not None:
                if user["is_platform_admin"]:
                    raise ValidationFailed("A platform administrator reaches every team and holds no membership.")
                if conn.execute("SELECT 1 FROM teams WHERE id = ?", (team_id,)).fetchone() is None:
                    raise NotFound(f"Team {team_id} was not found.")
            else:
                carried = conn.execute(
                    "SELECT team_id, role FROM user_setup_links WHERE user_id = ? AND used_at IS NULL", (user_id,)
                ).fetchone()
                if carried is not None:
                    team_id, role = carried["team_id"], carried["role"]
            return self._issue_setup_link(conn, user_id, team_id, role, created_by)

    def setup_link_info(self, token: str) -> dict[str, Any]:
        """What the setup page shows for a usable link: the username and the team and role it grants.

        An expired link is told so (``SetupLinkExpired``): whoever holds the token already knew it existed. Every
        other link that cannot be used (unknown, used, replaced, or for a disabled user) is the same ``NotFound``.
        """
        row = self.ctx.db.one(
            "SELECT l.expires_at, l.used_at, l.role, u.username, u.status, t.name AS team_name "
            "FROM user_setup_links l JOIN users u ON u.id = l.user_id LEFT JOIN teams t ON t.id = l.team_id "
            "WHERE l.token_hash = ?",
            (sha256_text(token),),
        )
        if row is None or row["used_at"] is not None or row["status"] != "active":
            raise NotFound(_BAD_LINK)
        if row["expires_at"] <= now_iso():
            raise SetupLinkExpired("This setup link has expired. Ask an administrator for a new one.")
        return {"username": row["username"], "team_name": row["team_name"], "role": row["role"]}

    def setup_link_user(self, token: str) -> str | None:
        """The user a link was issued for, whatever its state (for the audit row of a failed attempt)."""
        user_id = self.ctx.db.scalar("SELECT user_id FROM user_setup_links WHERE token_hash = ?", (sha256_text(token),))
        return None if user_id is None else str(user_id)

    def redeem_setup_link(self, token: str, password: str) -> tuple[AccountIdentity, str, str, dict[str, str] | None]:
        """Use a setup link: set the user's password, grant the team and role it carries, and sign them in.

        Everything happens in one transaction that starts by consuming the link with a single conditional
        ``UPDATE`` whose row count decides: of two concurrent redemptions exactly one sees one row. A failed
        step (a weak password is rejected before this, a refused session after it) rolls the use back too.
        Returns the user, the new session's token and CSRF secret, and the grant (team id and role) or ``None``.
        """
        validate_password(password)
        self.setup_link_info(token)  # cheap refusal before spending Argon2 time; the UPDATE below decides
        password_hash = hash_password(password)
        token_hash = sha256_text(token)
        now = now_iso()
        with self.ctx.db.write() as conn:
            used = conn.execute(
                "UPDATE user_setup_links SET used_at = ? WHERE token_hash = ? AND used_at IS NULL AND expires_at > ? "
                "AND EXISTS (SELECT 1 FROM users u WHERE u.id = user_id AND u.status = 'active')",
                (now, token_hash, now),
            ).rowcount
            if used != 1:
                raise NotFound(_BAD_LINK)
            link = conn.execute(
                "SELECT user_id, team_id, role FROM user_setup_links WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            user_id = link["user_id"]
            conn.execute(
                "INSERT INTO local_credentials (user_id, password_hash, password_changed_at) VALUES (?, ?, ?) "
                "ON CONFLICT (user_id) DO UPDATE SET password_hash = excluded.password_hash, "
                "password_changed_at = excluded.password_changed_at",
                (user_id, password_hash, now),
            )
            # A new credential ends every session the user had (a reissued link doubles as a password reset).
            conn.execute(
                "UPDATE users SET auth_version = auth_version + 1, updated_at = ? WHERE id = ?", (now, user_id)
            )
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            grant: dict[str, str] | None = None
            if link["team_id"] is not None:
                grant = {"team_id": link["team_id"], "role": link["role"]}
                have = conn.execute(
                    "SELECT role FROM team_memberships WHERE team_id = ? AND user_id = ? AND source = 'local'",
                    (link["team_id"], user_id),
                ).fetchone()
                if have is None:
                    conn.execute(
                        "INSERT INTO team_memberships (team_id, user_id, role, source, created_at) "
                        "VALUES (?, ?, ?, 'local', ?)",
                        (link["team_id"], user_id, link["role"], now),
                    )
                elif ROLES.index(link["role"]) > ROLES.index(have["role"]):  # a link never demotes
                    conn.execute(
                        "UPDATE team_memberships SET role = ? WHERE team_id = ? AND user_id = ? AND source = 'local'",
                        (link["role"], link["team_id"], user_id),
                    )
            user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            session_token, csrf = self.create_session(user_id, expected_auth_version=user["auth_version"])
        identity: AccountIdentity = {
            "id": user["id"],
            "username": user["username"],
            "display_name": user["display_name"],
            "is_platform_admin": bool(user["is_platform_admin"]),
            "auth_version": user["auth_version"],
        }
        return identity, session_token, csrf, grant

    def list_users(self, user_id: str | None = None) -> list[dict[str, Any]]:
        """Every user (or just ``user_id``) with their memberships (empty for an administrator) and whether a
        setup link is waiting."""
        where, params = ("WHERE id = ?", (user_id,)) if user_id is not None else ("", ())
        users = [dict(r) for r in self.ctx.db.all(f"SELECT * FROM users {where} ORDER BY created_at, username", params)]
        members: dict[str, list[dict[str, Any]]] = {}
        for row in self.ctx.db.all(
            "SELECT m.user_id, m.team_id, m.role, t.slug, t.name FROM team_memberships m "
            "JOIN teams t ON t.id = m.team_id ORDER BY t.created_at, t.slug"
        ):
            members.setdefault(row["user_id"], []).append(
                {"team_id": row["team_id"], "team_slug": row["slug"], "team_name": row["name"], "role": row["role"]}
            )
        pending = {
            r["user_id"]
            for r in self.ctx.db.all(
                "SELECT user_id FROM user_setup_links WHERE used_at IS NULL AND expires_at > ?", (now_iso(),)
            )
        }
        for user in users:
            user["memberships"] = members.get(user["id"], [])
            user["setup_pending"] = user["id"] in pending
        return users

    def user_by_name(self, username: str) -> dict[str, Any] | None:
        row = self.ctx.db.one("SELECT * FROM users WHERE username = ?", (normalize_username(username),))
        return dict(row) if row is not None else None

    def update_user(self, user_id: str, *, display_name: str | None = None) -> dict[str, Any]:
        with self.ctx.db.write() as conn:
            if display_name is not None:
                changed = conn.execute(
                    "UPDATE users SET display_name = ?, updated_at = ? WHERE id = ?",
                    (display_name.strip(), now_iso(), user_id),
                ).rowcount
            else:
                changed = conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is not None
        if not changed:
            raise NotFound(f"User {user_id} was not found.")
        user = self.user(user_id)
        assert user is not None
        return user

    def set_user_status(self, user_id: str, status: str) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
        """Disable or re-enable a user. Returns the user and the API keys revoked, or ``None`` when nothing changed.

        Disabling is one transaction: the user's ``auth_version`` moves on, every session is deleted and every key
        they created is revoked, so access ends on their next call. Enabling brings back neither. The last active
        platform administrator cannot be disabled.
        """
        if status not in ("active", "disabled"):
            raise ValidationFailed("A user's status is 'active' or 'disabled'.")
        now = now_iso()
        revoked: list[dict[str, Any]] | None = None
        with self.ctx.db.write() as conn:
            user = conn.execute("SELECT status, is_platform_admin FROM users WHERE id = ?", (user_id,)).fetchone()
            if user is None:
                raise NotFound(f"User {user_id} was not found.")
            if user["status"] != status:
                if status == "disabled":
                    others = conn.execute(
                        "SELECT COUNT(*) FROM users WHERE is_platform_admin = 1 AND status = 'active' AND id != ?",
                        (user_id,),
                    ).fetchone()[0]
                    if user["is_platform_admin"] and others == 0:
                        raise Conflict("The last active platform administrator cannot be disabled.")
                    conn.execute("UPDATE users SET status = 'disabled' WHERE id = ?", (user_id,))
                    revoked = end_access(conn, user_id, sessions=True)
                else:
                    conn.execute("UPDATE users SET status = 'active', updated_at = ? WHERE id = ?", (now, user_id))
                    revoked = []
        result = self.user(user_id)
        assert result is not None
        return result, revoked

    def team_ref(self, ref: str) -> dict[str, Any] | None:
        """A team by id or slug."""
        return find_team(self.ctx.db, ref)

    # ---- sessions ------------------------------------------------------------------------------

    def create_session(
        self, user_id: str, *, expected_auth_version: int, absolute_seconds: int | None = None
    ) -> tuple[str, str]:
        """Issue a session only while the verified credential version is still current and active. It ends after
        ``absolute_seconds`` when given, else after the local session limit."""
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
                    after(settings.session_absolute_seconds if absolute_seconds is None else absolute_seconds, start),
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
        # A minute, or half the idle limit when that is shorter, so a busy session never looks idle.
        touch = min(SESSION_TOUCH_SECONDS, self.ctx.settings.session_idle_seconds // 2)
        if row["last_seen_at"] < after(-touch, now):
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
        self,
        name: str,
        scope: str,
        *,
        team_id: str,
        created_by_user_id: str,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        """Mint a personal key. Check its creator under the same write lock as the insert, so disabling or
        removing the creator cannot race a new key past revocation."""
        name = name.strip()
        if not name:
            raise ValidationFailed("Give the key a name.")
        if scope not in ("read", "full"):
            raise ValidationFailed("Key scope must be 'read' or 'full'.")
        start = timeutil.utcnow()
        try:
            expiry = parse_iso(expires_at) if expires_at is not None else parse_iso(after(90 * 86400, start))
            if expiry.tzinfo is None:
                raise ValueError("timezone required")
        except (ValueError, TypeError):
            raise ValidationFailed("Key expiry must be an ISO-8601 timestamp with a timezone.") from None
        if not start < expiry <= parse_iso(after(365 * 86400, start)):
            raise ValidationFailed("Key expiry must be in the future and no more than 365 days away.")
        secret, key_id, now = secrets.token_urlsafe(32), new_id(), iso(start)
        with self.ctx.db.write() as conn:
            user = conn.execute(
                "SELECT status, is_platform_admin FROM users WHERE id = ?", (created_by_user_id,)
            ).fetchone()
            roles = [
                r[0]
                for r in conn.execute(
                    "SELECT role FROM team_memberships WHERE team_id = ? AND user_id = ?", (team_id, created_by_user_id)
                )
            ]
            role = highest_role(roles)
            if user is None or user["status"] != "active" or (not user["is_platform_admin"] and role is None):
                raise Forbidden("Only active members or platform administrators can create a key for this team.")
            if not user["is_platform_admin"] and role == "viewer" and scope == "full":
                raise Forbidden("You are a viewer in this team. Viewers can create read keys only.")
            team = conn.execute("SELECT status FROM teams WHERE id = ?", (team_id,)).fetchone()
            if team is None:
                raise NotFound(f"Team {team_id} was not found.")
            if team["status"] != "active":
                raise TeamArchived("This team is archived. A platform administrator can unarchive it.")
            conn.execute(
                "INSERT INTO api_keys (id, name, scope, token_hash, team_id, created_by_user_id, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (key_id, name, scope, sha256_text(secret), team_id, created_by_user_id, iso(expiry), now),
            )
            result = dict(conn.execute(self._KEY_INFO + " WHERE k.id = ?", (key_id,)).fetchone())
        return {**result, "key": secret}

    def list_keys(self, team_id: str, *, creator_id: str | None = None) -> list[dict[str, Any]]:
        where = "k.team_id = ?"
        params: tuple[str, ...] = (team_id,)
        if creator_id is not None:
            where += " AND k.created_by_user_id = ?"
            params += (creator_id,)
        return [dict(r) for r in self.ctx.db.all(self._KEY_INFO + f" WHERE {where} ORDER BY k.rowid", params)]

    def list_keys_of_user(self, user_id: str) -> list[dict[str, Any]]:
        """Every key the user created, in any team: the keys that disabling them revokes."""
        return [
            dict(r)
            for r in self.ctx.db.all(self._KEY_INFO + " WHERE k.created_by_user_id = ? ORDER BY k.rowid", (user_id,))
        ]

    _KEY_INFO = (
        "SELECT k.id, k.name, k.scope, k.team_id, t.name AS team_name, t.slug AS team_slug, "
        "k.created_by_user_id, u.username AS creator_username, k.expires_at, k.created_at, k.last_used_at "
        "FROM api_keys k JOIN teams t ON t.id = k.team_id JOIN users u ON u.id = k.created_by_user_id"
    )

    def get_key(self, key_id: str) -> dict[str, Any] | None:
        row = self.ctx.db.one(self._KEY_INFO + " WHERE k.id = ?", (key_id,))
        return dict(row) if row is not None else None

    def revoke_key(self, key_id: str) -> bool:
        with self.ctx.db.write() as conn:
            cur = conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
            return cur.rowcount > 0

    def key_for(self, secret: str) -> dict[str, Any] | None:
        row = self.ctx.db.one(
            "SELECT k.id, k.name, k.scope, k.team_id, k.created_by_user_id, k.expires_at, u.is_platform_admin "
            "FROM api_keys k JOIN users u ON u.id = k.created_by_user_id "
            "WHERE k.token_hash = ? AND k.expires_at > ? AND u.status = 'active'",
            (sha256_text(secret), now_iso()),
        )
        if row is None:
            return None
        role = (
            "platform_admin"
            if row["is_platform_admin"]
            else highest_role(
                r["role"]
                for r in self.ctx.db.all(
                    "SELECT role FROM team_memberships WHERE team_id = ? AND user_id = ?",
                    (row["team_id"], row["created_by_user_id"]),
                )
            )
        )
        if role is None:
            return None
        self._touch_key(row["id"])
        return {**dict(row), "role_cap": role}

    def _touch_key(self, key_id: str) -> None:
        """Record use at most once a minute, so a busy key doesn't write on every request."""
        self.ctx.db.execute(
            "UPDATE api_keys SET last_used_at = ? WHERE id = ? AND (last_used_at IS NULL OR last_used_at < ?)",
            (now_iso(), key_id, after(-KEY_LAST_USED_THROTTLE_SECONDS)),
        )
