"""Test helpers that seed teams, users and memberships straight into SQLite and mint real credentials.

Requests made with these credentials go through the real request guard and authorization over HTTP
(``TestClient``). Nothing here talks to the guard or to ``authz``, so a test that uses it checks the
application against what the database says, not against its own helpers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from ragcentre.accounts import SESSION_COOKIE
from ragcentre.context import AppContext
from ragcentre.hashing import new_id, sha256_text
from ragcentre.teams import create_team
from ragcentre.timeutil import now_iso

TEAM_HEADER = "X-RAGCentre-Team-ID"


def seed_user(ctx: AppContext, username: str, *, platform_admin: bool = False) -> str:
    """A user row with no password. Sessions for it are made with :func:`login`."""
    user_id = new_id()
    now = now_iso()
    ctx.db.execute(
        "INSERT INTO users (id, username, display_name, status, is_platform_admin, auth_version, created_at, updated_at) "
        "VALUES (?, ?, ?, 'active', ?, 0, ?, ?)",
        (user_id, username, username, int(platform_admin), now, now),
    )
    return user_id


def add_member(ctx: AppContext, team_id: str, user_id: str, role: str, source: str = "local") -> None:
    ctx.db.execute(
        "INSERT INTO team_memberships (team_id, user_id, role, source, created_at) VALUES (?, ?, ?, ?, ?)",
        (team_id, user_id, role, source, now_iso()),
    )


def remove_member(ctx: AppContext, team_id: str, user_id: str) -> None:
    ctx.db.execute("DELETE FROM team_memberships WHERE team_id = ? AND user_id = ?", (team_id, user_id))


def set_role(ctx: AppContext, team_id: str, user_id: str, role: str) -> None:
    ctx.db.execute(
        "UPDATE team_memberships SET role = ? WHERE team_id = ? AND user_id = ? AND source = 'local'",
        (role, team_id, user_id),
    )


def set_team_status(ctx: AppContext, team_id: str, status: str) -> None:
    ctx.db.execute("UPDATE teams SET status = ? WHERE id = ?", (status, team_id))


@dataclass(frozen=True)
class Credential:
    """A way to call the API: a cookie session (with its CSRF secret) or a bearer key."""

    name: str
    headers: dict[str, str]
    csrf: str | None = None

    def for_request(self, method: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = dict(self.headers)
        if self.csrf is not None and method in {"POST", "PUT", "PATCH", "DELETE"}:
            headers["X-RAGCentre-CSRF"] = self.csrf
        return {**headers, **(extra or {})}


def login(ctx: AppContext, user_id: str, name: str) -> Credential:
    token, csrf = ctx.accounts.create_session(user_id, expected_auth_version=0)
    return Credential(name, {"Cookie": f"{SESSION_COOKIE}={token}"}, csrf)


def mint_key(ctx: AppContext, name: str, scope: str, team_id: str | None, user_id: str | None = None) -> Credential:
    """A key for ``team_id``. ``None`` makes one tied to no team, the way keys were before teams: it is
    inserted directly, because the service refuses to create one."""
    if team_id is not None:
        secret = ctx.accounts.create_key(name, scope, team_id=team_id, created_by_user_id=user_id)["key"]
    else:
        secret = f"legacy-{new_id()}"
        ctx.db.execute(
            "INSERT INTO api_keys (id, name, scope, token_hash, team_id, created_by_user_id, created_at) "
            "VALUES (?, ?, ?, ?, NULL, NULL, ?)",
            (new_id(), name, scope, sha256_text(secret), now_iso()),
        )
    return Credential(name, {"Authorization": f"Bearer {secret}"})


@dataclass
class World:
    """Teams A and B, users in the roles the isolation suite needs, and a credential for each."""

    ctx: AppContext
    client: TestClient
    teams: dict[str, dict[str, Any]]
    users: dict[str, str]
    creds: dict[str, Credential] = field(default_factory=dict)

    def call(self, who: str, method: str, path: str, *, team: str | None = None, **kwargs: Any) -> Any:
        """One request as ``who``. ``team`` is sent as the team header (a slug)."""
        extra = dict(kwargs.pop("headers", None) or {})
        if team is not None:
            extra[TEAM_HEADER] = team
        cred = self.creds[who]
        return self.client.request(method, path, headers=cred.for_request(method, extra), **kwargs)


def build_world(ctx: AppContext, client: TestClient) -> World:
    """Teams ``a`` and ``b``; ``a_owner``, ``a_editor``, ``a_viewer``, ``b_owner``, ``a_and_b`` (viewer in A,
    owner in B), ``admin`` (a platform administrator with no memberships) and ``nobody`` (no memberships);
    and a read and a full key for each team plus one tied to no team."""
    teams = {slug: create_team(ctx.db, slug.upper(), slug) for slug in ("a", "b")}
    users = {
        name: seed_user(ctx, name, platform_admin=name == "admin")
        for name in ("a_owner", "a_editor", "a_viewer", "b_owner", "a_and_b", "admin", "nobody")
    }
    for team, name, role in (
        ("a", "a_owner", "owner"),
        ("a", "a_editor", "editor"),
        ("a", "a_viewer", "viewer"),
        ("b", "b_owner", "owner"),
        ("a", "a_and_b", "viewer"),
        ("b", "a_and_b", "owner"),
    ):
        add_member(ctx, teams[team]["id"], users[name], role)
    world = World(ctx, client, teams, users)
    for name, user_id in users.items():
        world.creds[name] = login(ctx, user_id, name)
    for slug in ("a", "b"):
        for scope in ("read", "full"):
            world.creds[f"key_{slug}_{scope}"] = mint_key(ctx, f"{slug}-{scope}", scope, teams[slug]["id"])
    world.creds["key_legacy"] = mint_key(ctx, "legacy", "full", None)
    world.creds["anonymous"] = Credential("anonymous", {})
    return world


_MIGRATIONS = Path(__file__).resolve().parent.parent / "src" / "ragcentre" / "db" / "migrations"
# Bookkeeping the guard may write on any authenticated request.
_BOOKKEEPING = {("api_keys", "last_used_at"), ("user_sessions", "last_seen_at")}


def schema_tables() -> list[str]:
    """Every ordinary table the migrations create (not the virtual index tables)."""
    names: list[str] = []
    for path in sorted(_MIGRATIONS.glob("*.sql")):
        names += re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", path.read_text())
    return names


# The audit tables are written by design when a call is denied, so a snapshot of "everything else" leaves them
# out and ``audit_events`` is asserted on separately.
AUDIT_TABLES = ("audit_events", "team_query_counts")


def audit_rows(ctx: AppContext, after: int = 0) -> list[dict[str, Any]]:
    """The audit events written after event ``after`` (the highest id before the call under test)."""
    return [dict(r) for r in ctx.db.all("SELECT * FROM audit_events WHERE id > ? ORDER BY id", (after,))]


def last_audit_id(ctx: AppContext) -> int:
    return int(ctx.db.scalar("SELECT coalesce(MAX(id), 0) FROM audit_events"))


def snapshot(ctx: AppContext) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every schema table except the audit tables, so a denied call can be shown to change
    nothing (rows, not counts)."""
    result: dict[str, list[tuple[Any, ...]]] = {}
    for table in (t for t in schema_tables() if t not in AUDIT_TABLES):
        columns = [c["name"] for c in ctx.db.all(f"PRAGMA table_info({table})")]
        keep = [c for c in columns if (table, c) not in _BOOKKEEPING]
        rows = ctx.db.all(f"SELECT {', '.join(keep)} FROM {table}")
        result[table] = sorted((tuple(r) for r in rows), key=repr)
    return result


def first_team(ctx: AppContext) -> str:
    """The id of the oldest team, for tests that need a team but do not care which."""
    team_id = ctx.db.scalar("SELECT id FROM teams ORDER BY created_at, slug LIMIT 1")
    assert team_id is not None, "this test needs a team before it mints a key"
    return str(team_id)
