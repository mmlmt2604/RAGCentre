"""Personal keys expire and follow their creator's current access on the next request."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from ragcentre.errors import Forbidden, ValidationFailed
from ragcentre.timeutil import after, parse_iso
from users_support import Caller, Env, install_clock, open_env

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


def _mint(caller: Caller, team: str, scope: str = "read", **extra: object) -> dict:
    response = caller.post("/keys", team=team, json={"name": f"{team}-cli", "scope": scope, **extra})
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize("role", ["viewer", "editor", "owner"])
def test_members_mint_list_and_revoke_their_own_keys(env: Env, role: str) -> None:
    team = env.create_team("a")
    caller = env.onboard("member", team["id"], role)
    own = _mint(caller, "a")
    other = _mint(env.admin, "a")
    listed = caller.get("/keys", team="a").json()["items"]
    assert {k["id"] for k in listed} == ({own["id"], other["id"]} if role == "owner" else {own["id"]})
    assert {k["id"] for k in env.admin.get("/keys", team="a").json()["items"]} == {own["id"], other["id"]}
    for key in listed:
        assert key["team_name"] == "A" and key["team_slug"] == "a"
        assert key["created_by_user_id"] and key["creator_username"]
        assert key["expires_at"] and "key" not in key and "token_hash" not in key
    revoked = caller.delete(f"/keys/{other['id']}")
    assert revoked.status_code == (204 if role == "owner" else 403)
    assert caller.delete(f"/keys/{own['id']}").status_code == 204
    assert env.key(own["key"]).get("/corpora").status_code == 401


@pytest.mark.parametrize("role", ["viewer", "editor", "owner"])
def test_mint_scope_cannot_exceed_creator_role(env: Env, role: str) -> None:
    team = env.create_team("a")
    caller = env.onboard("member", team["id"], role)
    full = caller.post("/keys", team="a", json={"name": "full", "scope": "full"})
    assert full.status_code == (403 if role == "viewer" else 201)
    assert caller.post("/keys", team="a", json={"name": "admin", "scope": "admin"}).status_code == 422
    _mint(caller, "a", "read")


def test_key_whoami_exposes_identity_expiry_and_changing_role_cap(env: Env) -> None:
    team = env.create_team("a")
    editor = env.onboard("editor", team["id"], "editor")
    key = _mint(editor, "a", "full", expires_at=after(DAY))
    caller = env.key(key["key"])
    before = caller.get("/auth/whoami").json()
    assert before == {
        "kind": "key",
        "scope": "full",
        "effective_scope": "full",
        "role_cap": "editor",
        "key_id": key["id"],
        "key_name": key["name"],
        "expires_at": after(DAY),
        "team_id": team["id"],
        "team_name": "A",
        "team_slug": "a",
    }
    assert env.admin.put(f"/teams/{team['id']}/members/editor", json={"role": "viewer"}).status_code == 200
    narrowed = caller.get("/auth/whoami").json()
    assert narrowed == {**before, "role_cap": "viewer", "effective_scope": "read"}
    denied = caller.post("/corpora", json={"name": "no"})
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "forbidden"
    session = editor.get("/auth/whoami", team="a").json()
    assert session["user"]["username"] == "editor" and session["role_cap"] == "viewer"
    assert session["team_id"] == team["id"] and session["effective_scope"] == "read"
    assert "key_id" not in session
    assert editor.get("/auth/whoami").json()["user"]["memberships"][0]["role"] == "viewer"


@pytest.mark.parametrize("path", ["/corpora", "/auth/whoami", "/teams"])
def test_key_team_header_conflict_does_not_disclose_team_existence(env: Env, path: str) -> None:
    env.create_team("a")
    env.create_team("b")
    caller = env.key(_mint(env.admin, "a")["key"])
    foreign = caller.get(path, team="b")
    missing = caller.get(path, team="missing")
    assert foreign.status_code == missing.status_code == 400
    assert foreign.content == missing.content
    assert foreign.json()["error"]["code"] == "team_conflict"
    assert caller.get(path, team="a").status_code == 200


def test_resource_header_conflict_and_foreign_corpus_are_hidden(env: Env) -> None:
    a, b = env.create_team("a"), env.create_team("b")
    own = env.admin.post("/corpora", team="a", json={"name": "own"}).json()["id"]
    foreign = env.admin.post("/corpora", team="b", json={"name": "foreign"}).json()["id"]
    caller = env.key(_mint(env.admin, a["id"])["key"])
    assert caller.get(f"/corpora/{own}", team="b").json()["error"]["code"] == "team_conflict"
    hidden = caller.get(f"/corpora/{foreign}")
    env.ctx.db.execute("DELETE FROM corpora WHERE id = ?", (foreign,))
    absent = caller.get(f"/corpora/{foreign}")
    assert hidden.status_code == absent.status_code == 404
    assert hidden.content == absent.content
    assert [t["id"] for t in caller.get("/teams").json()["items"]] == [a["id"]]
    assert b["id"] not in caller.get("/teams").text


@pytest.mark.parametrize("action", ["disable", "remove_local", "remove_idp"])
def test_creator_revocation_kills_keys_on_the_next_call(env: Env, action: str) -> None:
    team = env.create_team("a")
    owner = env.onboard("owner", team["id"], "owner")
    member = env.onboard("member", team["id"], "editor")
    user_id = member.get("/auth/me").json()["id"]
    key = _mint(member, "a", "full")
    caller = env.key(key["key"])
    assert caller.get("/corpora").status_code == 200
    if action == "disable":
        assert env.admin.patch(f"/users/{user_id}", json={"status": "disabled"}).status_code == 200
    else:
        from ragcentre.teams import remove_member

        if action == "remove_idp":
            env.ctx.db.execute("UPDATE team_memberships SET source = 'idp' WHERE user_id = ?", (user_id,))
        remove_member(env.ctx.db, team["id"], user_id, source="idp" if action == "remove_idp" else "local")
    assert caller.get("/corpora").status_code == 401
    assert caller.get("/auth/whoami").json()["error"]["message"] == "This key is unknown or was revoked."
    assert key["id"] not in owner.get("/keys", team="a").text


@pytest.mark.parametrize("action", ["self", "owner", "disable", "remove"])
def test_key_audit_keeps_team_creator_and_scope_without_secrets(
    env: Env, action: str, caplog: pytest.LogCaptureFixture
) -> None:
    team = env.create_team("a")
    owner = env.onboard("owner", team["id"], "owner")
    member = env.onboard("member", team["id"], "editor")
    creator = member.get("/auth/me").json()["id"]
    with caplog.at_level("INFO"):
        key = _mint(member, "a", "full")
        if action in {"self", "owner"}:
            caller = member if action == "self" else owner
            assert caller.delete(f"/keys/{key['id']}").status_code == 204
        elif action == "disable":
            assert env.admin.patch(f"/users/{creator}", json={"status": "disabled"}).status_code == 200
        else:
            assert owner.delete(f"/teams/{team['id']}/members/member").status_code == 204
        assert env.key(key["key"]).get("/corpora").status_code == 401
    rows = env.ctx.db.all("SELECT * FROM audit_events WHERE target_id = ? ORDER BY id", (key["id"],))
    assert [r["action"] for r in rows] == ["key.create", "key.revoke"]
    for row in rows:
        assert (row["team_id"], row["key_creator_user_id"], row["key_scope"]) == (team["id"], creator, "full")
    serialized = env.admin.get(f"/teams/{team['id']}/audit").text
    assert creator in serialized and '"key_scope":"full"' in serialized
    assert key["key"] not in serialized + caplog.text + repr([dict(r) for r in rows])


def test_api_enforces_expiry_maximum(env: Env) -> None:
    team = env.create_team("a")
    for expiry in (after(-1), after(365 * DAY + 1), "invalid", "2026-01-01T00:00:00"):
        response = env.admin.post(
            "/keys", team=team["id"], json={"name": "invalid", "scope": "read", "expires_at": expiry}
        )
        assert response.status_code == 422
    key = _mint(env.admin, "a", expires_at=after(365 * DAY))
    assert key["expires_at"] == after(365 * DAY)


def test_read_key_is_refused_on_every_write_route_from_the_policy_table(env: Env) -> None:
    import re

    from ragcentre.api.policy import ROUTES, Policy
    from teams_support import snapshot

    env.create_team("a")
    caller = env.key(_mint(env.admin, "a")["key"])
    before = snapshot(env.ctx)
    for route in ROUTES:
        if route.method not in {"POST", "PUT", "PATCH", "DELETE"} or route.policy in {Policy.PUBLIC, Policy.READ}:
            continue
        path = re.sub(r"\{[^}]+\}", "missing", route.template).removeprefix("/v1")
        response = caller.request(route.method, path, json={"name": "must-not-exist"})
        assert response.status_code == 403, (route, response.text)
        assert response.json()["error"]["code"] == "forbidden", (route, response.text)
        assert snapshot(env.ctx) == before


def test_full_key_is_refused_on_every_management_route_from_the_policy_table(env: Env) -> None:
    import re

    from ragcentre.api.capabilities import Capability
    from ragcentre.api.policy import ROUTES
    from teams_support import snapshot

    env.create_team("a")
    caller = env.key(_mint(env.admin, "a", "full")["key"])
    before = snapshot(env.ctx)
    forbidden = {Capability.PROVIDERS_MANAGE, Capability.MEMBERS_MANAGE, Capability.KEYS_MANAGE, Capability.KEYS_OWN}
    for route in ROUTES:
        if route.capability not in forbidden:
            continue
        path = re.sub(r"\{[^}]+\}", "missing", route.template).removeprefix("/v1")
        response = caller.request(route.method, path, json={})
        assert response.status_code == 403, (route, response.text)
        assert response.json()["error"]["code"] == "forbidden", (route, response.text)
        assert snapshot(env.ctx) == before


def test_promoting_a_read_key_creator_does_not_widen_scope(env: Env) -> None:
    team = env.create_team("a")
    member = env.onboard("member", team["id"], "viewer")
    key = _mint(member, "a")
    assert env.admin.put(f"/teams/{team['id']}/members/member", json={"role": "owner"}).status_code == 200
    caller = env.key(key["key"])
    identity = caller.get("/auth/whoami").json()
    assert identity["scope"] == identity["effective_scope"] == "read" and identity["role_cap"] == "owner"
    assert caller.post("/corpora", json={"name": "no"}).status_code == 403


def test_removing_an_idp_grant_revokes_keys_even_with_a_local_grant(env: Env) -> None:
    from ragcentre.teams import remove_member

    team = env.create_team("a")
    member = env.onboard("member", team["id"], "editor")
    user_id = member.get("/auth/me").json()["id"]
    env.ctx.db.execute(
        "INSERT INTO team_memberships (team_id, user_id, role, source, created_at) VALUES (?, ?, 'editor', 'idp', ?)",
        (team["id"], user_id, after(0)),
    )
    key = _mint(member, "a", "full")
    revoked = remove_member(env.ctx.db, team["id"], user_id, source="idp")
    assert [k["id"] for k in revoked] == [key["id"]]
    assert env.key(key["key"]).get("/corpora").status_code == 401
    assert member.get("/corpora", team="a").status_code == 200
