"""Teams: the owners of corpora. Pure database helpers shared by the API, the CLI and first-run setup."""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Final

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
