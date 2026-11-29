"""Disabling a person cuts their access at once; enabling them does not bring anything back."""

from __future__ import annotations

from pathlib import Path

import pytest

from users_support import PASSWORD, Env, audit_actions, database_bytes, install_clock, last_audit, open_env


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    with open_env(tmp_path, clock=install_clock(monkeypatch)) as e:
        yield e


def _uid(env: Env, username: str) -> str:
    return str(env.ctx.db.scalar("SELECT id FROM users WHERE username = ?", (username,)))


def _disable(env: Env, username: str) -> None:
    assert env.admin.patch(f"/users/{_uid(env, username)}", json={"status": "disabled"}).status_code == 200


def test_a_disabled_user_loses_login_session_and_keys_at_once(env: Env) -> None:
    team = env.create_team("a")
    ana = env.onboard("ana", team["id"], "owner")  # only owners make keys
    key = ana.post("/keys", json={"name": "ci", "scope": "full"}, team="a")
    assert key.status_code == 201, key.text
    bearer = env.key(key.json()["key"])
    assert bearer.get("/corpora").status_code == 200
    assert ana.get("/auth/me").status_code == 200

    _disable(env, "ana")

    assert ana.get("/auth/me").status_code == 401
    assert bearer.get("/corpora").status_code == 401
    assert env.browser().post("/auth/login", json={"username": "ana", "password": PASSWORD}).status_code == 401
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM user_sessions WHERE user_id = ?", (_uid(env, "ana"),)) == 0
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM api_keys WHERE created_by_user_id = ?", (_uid(env, "ana"),)) == 0


def test_the_login_form_never_says_the_account_is_disabled(env: Env) -> None:
    env.onboard("ana")
    _disable(env, "ana")
    wrong = env.browser().post("/auth/login", json={"username": "ana", "password": "nope-nope-nope-nope"})
    right = env.browser().post("/auth/login", json={"username": "ana", "password": PASSWORD})
    assert (wrong.status_code, right.status_code) == (401, 401)
    assert wrong.json() == right.json()
    assert "disabled" not in right.text.lower()


def test_a_signed_in_user_who_is_disabled_is_told_so(env: Env) -> None:
    ana = env.onboard("ana")
    # Flip the status without the API so the session survives and the per-request check is what answers.
    env.ctx.db.execute("UPDATE users SET status = 'disabled' WHERE username = 'ana'")
    response = ana.get("/auth/me")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "user_disabled"
    assert response.json()["error"]["message"] == "This account is disabled. Ask an administrator."
    assert env.browser().get("/auth/me").json()["error"]["code"] == "unauthorized"


def test_enabling_restores_login_but_not_keys_or_old_sessions(env: Env) -> None:
    team = env.create_team("a")
    ana = env.onboard("ana", team["id"], "owner")
    secret = ana.post("/keys", json={"name": "ci", "scope": "full"}, team="a").json()["key"]
    _disable(env, "ana")
    assert env.admin.patch(f"/users/{_uid(env, 'ana')}", json={"status": "active"}).status_code == 200
    assert env.key(secret).get("/corpora").status_code == 401, "a revoked key came back"
    assert ana.get("/auth/me").status_code == 401, "an ended session came back"
    again = env.login("ana")
    assert [m["role"] for m in again.get("/auth/me").json()["memberships"]] == ["owner"]  # the membership stays
    assert again.get("/keys").json() == [] or again.get("/keys").json().get("items", []) == []


def test_the_last_active_platform_admin_cannot_be_disabled(env: Env) -> None:
    assert env.admin.patch(f"/users/{_uid(env, 'root')}", json={"status": "disabled"}).status_code == 409
    assert env.admin.get("/auth/me").status_code == 200
    env.onboard("boss", is_platform_admin=True)
    _disable(env, "boss")  # another active admin remains


def test_disabling_twice_is_one_event(env: Env) -> None:
    env.onboard("ana")
    mark = last_audit(env)
    _disable(env, "ana")
    _disable(env, "ana")
    assert [a for a, *_ in audit_actions(env, mark)].count("user.disable") == 1


def test_a_disabled_user_cannot_be_given_a_membership(env: Env) -> None:
    team = env.create_team("a")
    env.onboard("ana")
    _disable(env, "ana")
    assert env.admin.put(f"/teams/{team['id']}/members/ana", json={"role": "viewer"}).status_code == 409


def test_a_display_name_can_change_and_nothing_else_by_patch(env: Env) -> None:
    env.onboard("ana")
    user_id = _uid(env, "ana")
    renamed = env.admin.patch(f"/users/{user_id}", json={"display_name": "Ana Q"})
    assert renamed.status_code == 200 and renamed.json()["display_name"] == "Ana Q"
    assert env.admin.patch(f"/users/{user_id}", json={}).status_code == 422
    assert env.admin.patch(f"/users/{user_id}", json={"status": "gone"}).status_code == 422
    assert env.admin.patch(f"/users/{user_id}", json={"is_platform_admin": True}).status_code == 422
    assert env.admin.patch("/users/missing", json={"status": "disabled"}).status_code == 404


def test_an_owner_cannot_disable_anyone(env: Env) -> None:
    team = env.create_team("a")
    owner = env.onboard("owner", team["id"], "owner")
    env.onboard("ana", team["id"], "viewer")
    assert owner.patch(f"/users/{_uid(env, 'ana')}", json={"status": "disabled"}).status_code == 403
    assert env.ctx.db.scalar("SELECT status FROM users WHERE username = 'ana'") == "active"


# ---- audit rows --------------------------------------------------------------------------------


def test_each_action_writes_a_row_and_none_holds_a_secret(env: Env) -> None:
    team = env.create_team("a")
    bob = env.onboard("bob", team["id"], "owner")  # keeps the team owned while ana comes and goes
    mark = last_audit(env)
    created = env.create_user("ana", team["id"], "editor")
    token = created["setup_link"]["token"]
    ana = env.browser()
    redeemed = ana.post(f"/auth/setup-link/{token}", json={"password": PASSWORD})
    ana.csrf = redeemed.json()["csrf"]
    env.admin.put(f"/teams/{team['id']}/members/ana", json={"role": "owner"})
    key = ana.post("/keys", json={"name": "ci", "scope": "full"}, team="a").json()["key"]
    assert bob.get("/auth/me").status_code == 200
    env.browser().get("/auth/setup-link/not-a-real-token-at-all")
    env.admin.post(f"/users/{created['user']['id']}/setup-link")
    env.admin.put(f"/teams/{team['id']}/members/ana", json={"role": "viewer"})
    env.admin.delete(f"/teams/{team['id']}/members/ana")
    env.admin.patch(f"/users/{created['user']['id']}", json={"status": "disabled"})
    env.admin.patch(f"/users/{created['user']['id']}", json={"status": "active"})

    actions = [a for a, *_ in audit_actions(env, mark)]
    for expected in (
        "user.create",
        "setup_link.create",
        "setup_link.redeem",
        "membership.set",
        "membership.remove",
        "user.disable",
        "user.enable",
        "setup_link.failed",
        "key.revoke",
    ):
        assert expected in actions, (expected, actions)

    rows = "\n".join(str(tuple(r)) for r in env.ctx.db.all("SELECT * FROM audit_events WHERE id > ?", (mark,)))
    data = database_bytes(env)
    for secret in (token, PASSWORD, key, "not-a-real-token-at-all"):
        assert secret not in rows
    # The audit tables hold ids and codes only; the raw file never holds the link or the password either.
    assert token.encode() not in data and PASSWORD.encode() not in data


def test_failed_redemptions_are_capped_like_failed_logins(env: Env) -> None:
    mark = last_audit(env)
    prober = env.browser(client=("203.0.113.7", 1))
    for i in range(15):
        prober.get(f"/auth/setup-link/guess-{i}")
    failed = [a for a, *_ in audit_actions(env, mark)].count("setup_link.failed")
    assert 1 <= failed <= env.ctx.settings.audit_denied_per_minute
