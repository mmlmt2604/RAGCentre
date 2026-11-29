"""Personal keys expire and follow their creator's current access on the next request."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from ragcentre.errors import Forbidden, ValidationFailed
from ragcentre.timeutil import after, parse_iso
from users_support import Env, install_clock, open_env

DAY = 86400


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    with open_env(tmp_path, clock=install_clock(monkeypatch)) as e:
        yield e


def test_key_schema_requires_team_creator_and_expiry(env: Env) -> None:
    columns = {r["name"]: r for r in env.ctx.db.all("PRAGMA table_info(api_keys)")}
    for name in ("team_id", "created_by_user_id", "expires_at"):
        assert columns[name]["notnull"] == 1
    links = {r["from"]: r["table"] for r in env.ctx.db.all("PRAGMA foreign_key_list(api_keys)")}
    assert links["team_id"] == "teams"
    assert links["created_by_user_id"] == "users"
    with pytest.raises(sqlite3.IntegrityError):
        env.ctx.db.execute(
            "INSERT INTO api_keys (id, name, scope, token_hash, created_at) VALUES ('k', 'k', 'read', 'h', 'now')"
        )


def _admin_key(env: Env, **kwargs: object) -> dict:
    user_id = env.admin.get("/auth/me").json()["id"]
    team_id = str(env.ctx.db.scalar("SELECT id FROM teams LIMIT 1"))
    return env.ctx.accounts.create_key("expiry", "read", team_id=team_id, created_by_user_id=user_id, **kwargs)


def test_key_default_expiry_and_exact_boundary(env: Env) -> None:
    key = _admin_key(env)
    assert parse_iso(key["expires_at"]) - parse_iso(key["created_at"]) == timedelta(days=90)
    caller = env.key(key["key"])
    env.advance(90 * DAY - 1)
    assert caller.get("/corpora").status_code == 200
    env.advance(1)
    expired = caller.get("/corpora")
    unknown = env.key("unknown").get("/corpora")
    assert expired.status_code == unknown.status_code == 401
    assert expired.content == unknown.content
    assert expired.json()["error"]["message"] == "This key is unknown or was revoked."
    assert env.ctx.accounts.revoke_key(key["id"])
    assert caller.get("/corpora").content == expired.content


@pytest.mark.parametrize("expiry", ["bad", "2026-01-01T00:00:00", "", "past", "now", "too_far"])
def test_key_rejects_invalid_expiry(env: Env, expiry: str) -> None:
    assert env.clock is not None
    values = {"past": after(-1), "now": after(0), "too_far": after(365 * DAY + 1)}
    with pytest.raises(ValidationFailed):
        _admin_key(env, expires_at=values.get(expiry, expiry))
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM api_keys") == 0


def test_key_accepts_maximum_and_normalizes_timezone(env: Env) -> None:
    key = _admin_key(env, expires_at=after(365 * DAY))
    assert key["expires_at"] == after(365 * DAY)
    shifted = parse_iso(after(DAY)).isoformat()
    assert _admin_key(env, expires_at=shifted)["expires_at"] == after(DAY)


def test_full_key_follows_creator_demotion_and_removal(env: Env) -> None:
    team = env.create_team("a")
    editor = env.onboard("editor", team["id"], "editor")
    user_id = editor.get("/auth/me").json()["id"]
    key = env.ctx.accounts.create_key("a-cli", "full", team_id=team["id"], created_by_user_id=user_id)
    caller = env.key(key["key"])
    assert caller.post("/corpora", json={"name": "before"}).status_code == 201
    env.ctx.db.execute("UPDATE team_memberships SET role = 'viewer' WHERE user_id = ?", (user_id,))
    assert caller.post("/corpora", json={"name": "after"}).status_code == 403
    assert caller.get("/corpora").status_code == 200
    env.ctx.db.execute("DELETE FROM team_memberships WHERE user_id = ?", (user_id,))
    assert caller.get("/corpora").status_code == 401


def test_service_refuses_viewer_full_and_nonmember_keys(env: Env) -> None:
    team = env.create_team("a")
    viewer = env.onboard("viewer", team["id"], "viewer")
    user_id = viewer.get("/auth/me").json()["id"]
    with pytest.raises(Forbidden):
        env.ctx.accounts.create_key("bad", "full", team_id=team["id"], created_by_user_id=user_id)
    with pytest.raises(Forbidden):
        env.ctx.accounts.create_key("bad", "read", team_id="other", created_by_user_id=user_id)
