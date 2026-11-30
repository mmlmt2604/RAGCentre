"""Teams: the owners of corpora. Pure database helpers shared by the API, the CLI and first-run setup."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection
from typing import Any, Final, Literal

from ragcentre.api.capabilities import highest_role
from ragcentre.db.connection import Database
from ragcentre.errors import Conflict, NotFound, ValidationFailed
from ragcentre.hashing import new_id
from ragcentre.timeutil import now_iso

SLUG_RE: Final = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
ROLES: Final = ("viewer", "editor", "owner")
STATUSES: Final = ("active", "archived")


def slugify(name: str) -> str:
    """A slug derived from a team name: lowercase words joined by dashes, starting with a letter."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if slug and not slug[0].isalpha():
        slug = f"team-{slug}"
    slug = slug[:63].rstrip("-")
    if not SLUG_RE.match(slug):
        raise ValidationFailed("Give the team a name with letters or digits, or pass a slug.")
    return slug


def clean_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > 120:
        raise ValidationFailed("Give the team a name of at most 120 characters.")
    return name


def clean_slug(slug: str) -> str:
    slug = slug.strip().lower()
    if not SLUG_RE.match(slug):
        raise ValidationFailed("A team slug starts with a letter and has up to 63 lowercase letters, digits or dashes.")
    return slug


def insert_team(conn: sqlite3.Connection, name: str, slug: str | None = None) -> dict[str, Any]:
    """Insert a team inside the caller's transaction. A slug that is taken raises ``Conflict``."""
    name = clean_name(name)
    slug = clean_slug(slug) if slug is not None else slugify(name)
    team_id = new_id()
    try:
        conn.execute(
            "INSERT INTO teams (id, name, slug, status, created_at) VALUES (?, ?, ?, 'active', ?)",
            (team_id, name, slug, now_iso()),
        )
    except sqlite3.IntegrityError:
        raise Conflict(f"A team with the slug {slug!r} already exists.") from None
    row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    return dict(row)


def ensure_team(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    """The team a name maps to, created when it does not exist yet."""
    name = clean_name(name)
    row = conn.execute("SELECT * FROM teams WHERE slug = ?", (slugify(name),)).fetchone()
    return dict(row) if row is not None else insert_team(conn, name)


def create_team(db: Database, name: str, slug: str | None = None) -> dict[str, Any]:
    with db.write() as conn:
        return insert_team(conn, name, slug)


def corpus_team(db: Database, corpus_id: str) -> str:
    """The team that owns a corpus. Every fingerprint and cache key for the corpus's work derives from it."""
    team_id = db.scalar("SELECT team_id FROM corpora WHERE id = ?", (corpus_id,))
    if team_id is None:
        raise NotFound(f"Corpus {corpus_id} was not found.")
    return str(team_id)


def find_team(db: Database, ref: str) -> dict[str, Any] | None:
    """A team by id, else by slug."""
    row = db.one("SELECT * FROM teams WHERE id = ?", (ref,)) or db.one("SELECT * FROM teams WHERE slug = ?", (ref,))
    return dict(row) if row is not None else None


def list_teams(db: Database) -> list[dict[str, Any]]:
    return [dict(r) for r in db.all("SELECT * FROM teams ORDER BY created_at, slug")]


def update_team(db: Database, team_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    """Apply a partial update; keys are the columns to set. ``None`` when the team does not exist."""
    values: dict[str, Any] = {}
    for required in ("name", "slug", "status"):
        if required in changes and changes[required] is None:
            raise ValidationFailed(f"A team's {required} cannot be cleared.")
    if "name" in changes:
        values["name"] = clean_name(changes["name"])
    if "slug" in changes:
        values["slug"] = clean_slug(changes["slug"])
    if "status" in changes:
        if changes["status"] not in STATUSES:
            raise ValidationFailed("A team's status is 'active' or 'archived'.")
        values["status"] = changes["status"]
    if "external_group" in changes:
        group = changes["external_group"]
        values["external_group"] = group.strip() or None if isinstance(group, str) else None
    if "external_default_role" in changes:
        role = changes["external_default_role"]
        if role is not None and role not in ROLES:
            raise ValidationFailed("A team's default role is 'viewer', 'editor' or 'owner'.")
        values["external_default_role"] = role
    if "external_allow_owner" in changes:
        if not isinstance(changes["external_allow_owner"], bool):
            raise ValidationFailed("Whether the group may grant owner is true or false.")
        values["external_allow_owner"] = int(changes["external_allow_owner"])
    with db.write() as conn:
        if conn.execute("SELECT 1 FROM teams WHERE id = ?", (team_id,)).fetchone() is None:
            return None
        if values:
            assignments = ", ".join(f"{column} = ?" for column in values)
            try:
                conn.execute(f"UPDATE teams SET {assignments} WHERE id = ?", (*values.values(), team_id))
            except sqlite3.IntegrityError:
                raise Conflict(f"A team with the slug {values.get('slug')!r} already exists.") from None
        return dict(conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone())


def memberships_of(db: Database, user_id: str) -> dict[str, dict[str, Any]]:
    """A user's teams by team id, each with the effective role (the highest across membership sources)."""
    rows = db.all(
        "SELECT m.team_id, m.role, t.slug, t.name, t.status, t.created_at FROM team_memberships m "
        "JOIN teams t ON t.id = m.team_id WHERE m.user_id = ? ORDER BY t.created_at, t.slug",
        (user_id,),
    )
    roles: dict[str, list[str]] = {}
    for row in rows:
        roles.setdefault(row["team_id"], []).append(row["role"])
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["team_id"] not in result:
            role = highest_role(roles[row["team_id"]])
            result[row["team_id"]] = {
                "team_id": row["team_id"],
                "team_slug": row["slug"],
                "team_name": row["name"],
                "status": row["status"],
                "role": role,
            }
    return result


# ---- members ------------------------------------------------------------------------------------


def active_owner_count(conn: sqlite3.Connection, team_id: str) -> int:
    """Distinct active users who hold the owner role in a team, through any source."""
    row = conn.execute(
        "SELECT COUNT(DISTINCT m.user_id) FROM team_memberships m JOIN users u ON u.id = m.user_id "
        "WHERE m.team_id = ? AND m.role = 'owner' AND u.status = 'active'",
        (team_id,),
    ).fetchone()
    return int(row[0])


def _keep_an_owner(conn: sqlite3.Connection, team_id: str, owners_before: int) -> None:
    """Refuse a change that would leave a team that had an owner with none. Called inside the writer's
    transaction after the change: raising rolls it back, and the count is the one this transaction sees, so two
    requests cannot each remove a different owner."""
    if owners_before > 0 and active_owner_count(conn, team_id) == 0:
        raise Conflict("A team needs at least one owner. Make someone else an owner first.")


def revoke_keys_of_user(conn: sqlite3.Connection, user_id: str, team_id: str | None = None) -> list[dict[str, Any]]:
    """Delete the API keys a user created (in one team when given). Returns what was revoked (id, team)."""
    where = "created_by_user_id = ?"
    params: tuple[str, ...] = (user_id,)
    if team_id is not None:
        where, params = f"{where} AND team_id = ?", (user_id, team_id)
    revoked = [
        dict(r)
        for r in conn.execute(f"SELECT id, team_id, created_by_user_id, scope FROM api_keys WHERE {where}", params)
    ]
    conn.execute(f"DELETE FROM api_keys WHERE {where}", params)
    return revoked


def end_access(
    conn: sqlite3.Connection, user_id: str, team_id: str | None = None, *, sessions: bool = False
) -> list[dict[str, Any]]:
    """Take away what a user's credentials carry, in the caller's transaction: the keys they created (in one team
    when given) and, with ``sessions``, every browser session. Disabling a user and the identity provider removing
    a grant both end access here, so the two cannot drift apart. Returns the keys revoked."""
    if sessions:
        conn.execute(
            "UPDATE users SET auth_version = auth_version + 1, updated_at = ? WHERE id = ?", (now_iso(), user_id)
        )
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
    return revoke_keys_of_user(conn, user_id, team_id)


def sync_idp_memberships(conn: sqlite3.Connection, user_id: str, groups: Collection[str]) -> list[tuple[str, str]]:
    """Make a user's ``idp`` memberships match the groups the identity provider reported, in the caller's
    transaction. A team maps one group to one role; a mapping to ``owner`` gives ``editor`` unless a platform
    administrator allowed owners for that team. Rows of any other source are never read or written. A platform
    administrator holds no memberships, so they get none. Returns ``("set" | "remove", team_id)`` for each change."""
    wanted: dict[str, str] = {}
    admin = conn.execute("SELECT is_platform_admin FROM users WHERE id = ?", (user_id,)).fetchone()
    if groups and not (admin is not None and admin["is_platform_admin"]):
        marks = ",".join("?" for _ in groups)
        for team in conn.execute(
            "SELECT id, external_default_role AS role, external_allow_owner AS allow_owner FROM teams "
            f"WHERE external_default_role IS NOT NULL AND external_group IN ({marks})",
            tuple(groups),
        ):
            role = team["role"]
            wanted[team["id"]] = "editor" if role == "owner" and not team["allow_owner"] else role
    existing = {
        r["team_id"]: r["role"]
        for r in conn.execute(
            "SELECT team_id, role FROM team_memberships WHERE user_id = ? AND source = 'idp'", (user_id,)
        )
    }
    changes: list[tuple[str, str]] = []
    for team_id in existing.keys() - wanted.keys():
        conn.execute(
            "DELETE FROM team_memberships WHERE team_id = ? AND user_id = ? AND source = 'idp'", (team_id, user_id)
        )
        end_access(conn, user_id, team_id)
        changes.append(("remove", team_id))
    for team_id, role in wanted.items():
        if team_id not in existing:
            conn.execute(
                "INSERT INTO team_memberships (team_id, user_id, role, source, created_at) VALUES (?, ?, ?, 'idp', ?)",
                (team_id, user_id, role, now_iso()),
            )
        elif existing[team_id] != role:
            conn.execute(
                "UPDATE team_memberships SET role = ? WHERE team_id = ? AND user_id = ? AND source = 'idp'",
                (role, team_id, user_id),
            )
        else:
            continue
        changes.append(("set", team_id))
    return changes


def set_member_role(db: Database, team_id: str, user_id: str, role: str) -> str:
    """Give a user a local role in a team: ``added``, ``changed`` or ``unchanged``. Demoting the last owner is
    refused (``Conflict``), decided inside one ``BEGIN IMMEDIATE`` transaction."""
    if role not in ROLES:
        raise ValidationFailed("A role is 'viewer', 'editor' or 'owner'.")
    with db.write() as conn:
        owners_before = active_owner_count(conn, team_id)
        row = conn.execute(
            "SELECT role FROM team_memberships WHERE team_id = ? AND user_id = ? AND source = 'local'",
            (team_id, user_id),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO team_memberships (team_id, user_id, role, source, created_at) "
                "VALUES (?, ?, ?, 'local', ?)",
                (team_id, user_id, role, now_iso()),
            )
            change = "added"
        elif row["role"] == role:
            return "unchanged"
        else:
            conn.execute(
                "UPDATE team_memberships SET role = ? WHERE team_id = ? AND user_id = ? AND source = 'local'",
                (role, team_id, user_id),
            )
            change = "changed"
        _keep_an_owner(conn, team_id, owners_before)
    return change


def remove_member(
    db: Database, team_id: str, user_id: str, *, source: Literal["local", "idp"] = "local"
) -> list[dict[str, Any]]:
    """Remove a membership source. Removing an IdP grant or the final source revokes the user's keys in
    the same transaction, returning their metadata. ``NotFound`` when there is no such membership;
    removing the last owner is refused (``Conflict``)."""
    with db.write() as conn:
        owners_before = active_owner_count(conn, team_id)
        removed = conn.execute(
            "DELETE FROM team_memberships WHERE team_id = ? AND user_id = ? AND source = ?", (team_id, user_id, source)
        ).rowcount
        if removed == 0:
            raise NotFound("That user is not a member of this team.")
        _keep_an_owner(conn, team_id, owners_before)
        still = conn.execute(
            "SELECT 1 FROM team_memberships WHERE team_id = ? AND user_id = ?", (team_id, user_id)
        ).fetchone()
        return [] if still is not None and source == "local" else end_access(conn, user_id, team_id)


def list_members(db: Database, team_id: str) -> list[dict[str, Any]]:
    """A team's members, one row per user with the effective role and every source it comes from."""
    rows = db.all(
        "SELECT m.user_id, m.role, m.source, m.created_at, u.username, u.display_name, u.status "
        "FROM team_memberships m JOIN users u ON u.id = m.user_id WHERE m.team_id = ? ORDER BY u.username, m.source",
        (team_id,),
    )
    members: dict[str, dict[str, Any]] = {}
    for row in rows:
        member = members.setdefault(
            row["user_id"],
            {
                "username": row["username"],
                "display_name": row["display_name"],
                "status": row["status"],
                "roles": [],
                "sources": [],
                "since": row["created_at"],
            },
        )
        member["roles"].append(row["role"])
        member["sources"].append(row["source"])
        member["since"] = min(member["since"], row["created_at"])
    return [
        {**{k: v for k, v in m.items() if k != "roles"}, "role": highest_role(m["roles"])} for m in members.values()
    ]


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def member_candidates(db: Database, team_id: str, query: str, limit: int = 20) -> list[dict[str, str]]:
    """Active, non-administrator users who are not in the team yet and whose username or display name contains
    ``query``. Only the two names are returned."""
    pattern = _like(query.strip().lower())
    rows = db.all(
        "SELECT u.username, u.display_name FROM users u WHERE u.status = 'active' AND u.is_platform_admin = 0 "
        "AND (lower(u.username) LIKE ? ESCAPE '\\' OR lower(u.display_name) LIKE ? ESCAPE '\\') "
        "AND NOT EXISTS (SELECT 1 FROM team_memberships m WHERE m.team_id = ? AND m.user_id = u.id) "
        "ORDER BY u.username LIMIT ?",
        (pattern, pattern, team_id, limit),
    )
    return [{"username": r["username"], "display_name": r["display_name"]} for r in rows]
