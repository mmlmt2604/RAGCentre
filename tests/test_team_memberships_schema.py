"""The membership table and the ``is_platform_admin`` column: shape on a fresh database, and no insert path that omits the flag."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from ragcentre.context import AppContext
from ragcentre.hashing import new_id
from ragcentre.timeutil import now_iso

SRC = Path(__file__).resolve().parent.parent / "src" / "ragcentre"


def _unique_indexes(ctx: AppContext, table: str) -> list[list[str]]:
    return [
        [i["name"] for i in ctx.db.all(f"PRAGMA index_info({idx['name']})")]
        for idx in ctx.db.all(f"PRAGMA index_list({table})")
        if idx["unique"]
    ]


def test_memberships_table_has_the_planned_shape(ctx: AppContext) -> None:
    columns = {r["name"]: r for r in ctx.db.all("PRAGMA table_info(team_memberships)")}
    assert set(columns) == {"team_id", "user_id", "role", "source", "created_at"}
    assert all(c["notnull"] for c in columns.values())
    assert ["team_id", "user_id", "source"] in _unique_indexes(ctx, "team_memberships")
    refs = {r["from"]: r["table"] for r in ctx.db.all("PRAGMA foreign_key_list(team_memberships)")}
    assert refs == {"team_id": "teams", "user_id": "users"}


def _user(ctx: AppContext, **overrides: object) -> str:
    user_id = new_id()
    values = {"id": user_id, "username": f"u-{user_id}", "status": "active", "is_platform_admin": 0, **overrides}
    ctx.db.execute(
        f"INSERT INTO users ({', '.join(values)}, display_name, auth_version, created_at, updated_at) "
        f"VALUES ({', '.join('?' for _ in values)}, '', 0, ?, ?)",
        (*values.values(), now_iso(), now_iso()),
    )
    return user_id


def test_membership_roles_and_sources_are_constrained(ctx: AppContext) -> None:
    user = _user(ctx)
    insert = (
        "INSERT INTO team_memberships (team_id, user_id, role, source, created_at) VALUES ('team-main', ?, ?, ?, ?)"
    )
    ctx.db.execute(insert, (user, "viewer", "local", now_iso()))
    ctx.db.execute(insert, (user, "owner", "idp", now_iso()))  # one row per source
    with pytest.raises(sqlite3.IntegrityError):
        ctx.db.execute(insert, (user, "editor", "local", now_iso()))
    for role, source in (("admin", "local"), ("viewer", "scim")):
        with pytest.raises(sqlite3.IntegrityError):
            ctx.db.execute(insert, (_user(ctx), role, source, now_iso()))


def test_a_membership_needs_a_real_team_and_user(ctx: AppContext) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        ctx.db.execute(
            "INSERT INTO team_memberships (team_id, user_id, role, source, created_at) VALUES ('ghost', ?, 'viewer', 'local', ?)",
            (_user(ctx), now_iso()),
        )


def test_is_platform_admin_is_not_null_without_a_default(ctx: AppContext) -> None:
    column = next(r for r in ctx.db.all("PRAGMA table_info(users)") if r["name"] == "is_platform_admin")
    assert column["notnull"] == 1
    assert column["dflt_value"] is None
    with pytest.raises(sqlite3.IntegrityError):
        ctx.db.execute(
            "INSERT INTO users (id, username, status, auth_version, created_at, updated_at) "
            "VALUES ('u', 'u', 'active', 0, ?, ?)",
            (now_iso(), now_iso()),
        )
    with pytest.raises(sqlite3.IntegrityError):
        _user(ctx, is_platform_admin=2)


def test_every_user_insert_in_the_source_names_the_column() -> None:
    """A user is created by a statement that sets ``is_platform_admin``; none may lean on a default."""
    found = 0
    for path in sorted(SRC.rglob("*.py")):
        for match in re.finditer(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+users\b(?P<rest>.{0,400})", path.read_text(), re.S):
            found += 1
            columns = match.group("rest").split("VALUES", 1)[0]
            assert "is_platform_admin" in columns, f"{path.relative_to(SRC)} inserts a user without is_platform_admin"
    assert found >= 1, "the check found no user insert; update its pattern"
