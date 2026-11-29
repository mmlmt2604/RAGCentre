"""A platform admin creates a user and hands over one link; the link sets the password once."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from users_support import NEW_PASSWORD, PASSWORD, Env, database_bytes, install_clock, open_env


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    with open_env(tmp_path, clock=install_clock(monkeypatch)) as e:
        yield e


def test_a_new_user_joins_a_team_through_one_link(env: Env) -> None:
    team = env.create_team("a")
    created = env.create_user("ana", team["id"], "editor")
    assert created["user"]["username"] == "ana"
    assert created["user"]["setup_pending"] is True
    assert created["user"]["memberships"] == []  # nothing is granted until the link is used
    token = created["setup_link"]["token"]

    page = env.browser().get(f"/auth/setup-link/{token}")
    assert page.status_code == 200
    assert page.json() == {"username": "ana", "team_name": "A", "role": "editor"}  # all the page may know

    ana = env.browser()
    redeemed = ana.post(f"/auth/setup-link/{token}", json={"password": PASSWORD})
    assert redeemed.status_code == 200, redeemed.text
    assert redeemed.json()["user"]["memberships"] == [
        {"team_id": team["id"], "team_slug": "a", "team_name": "A", "role": "editor"}
    ]
    assert "ragcentre_session" in redeemed.headers["set-cookie"]
    ana.csrf = redeemed.json()["csrf"]
    me = ana.get("/auth/me").json()
    assert me["username"] == "ana" and me["is_platform_admin"] is False
    assert [(m["team_slug"], m["role"]) for m in me["memberships"]] == [("a", "editor")]
    assert env.login("ana").get("/auth/me").status_code == 200  # the password works for a normal sign-in
    assert env.admin.get(f"/users/{created['user']['id']}").json()["setup_pending"] is False


def test_the_team_is_named_by_slug_too(env: Env) -> None:
    team = env.create_team("a")
    assert env.create_user("ana", "a", "viewer")["setup_link"]["token"]
    assert team["slug"] == "a"


def test_a_link_works_once(env: Env) -> None:
    token = env.create_user("ana")["setup_link"]["token"]
    assert env.browser().post(f"/auth/setup-link/{token}", json={"password": PASSWORD}).status_code == 200
    again = env.browser().post(f"/auth/setup-link/{token}", json={"password": NEW_PASSWORD})
    assert again.status_code == 404
    assert env.browser().get(f"/auth/setup-link/{token}").status_code == 404
    # The first password stands: the second attempt changed nothing.
    assert env.login("ana", PASSWORD).get("/auth/me").status_code == 200


def test_used_unknown_and_replaced_links_are_the_same_answer(env: Env) -> None:
    created = env.create_user("ana")
    old = created["setup_link"]["token"]
    new = env.admin.post(f"/users/{created['user']['id']}/setup-link").json()["token"]
    assert env.browser().post(f"/auth/setup-link/{new}", json={"password": PASSWORD}).status_code == 200
    answers = {
        which: env.browser().get(f"/auth/setup-link/{token}")
        for which, token in (("replaced", old), ("used", new), ("unknown", "x" * 43))
    }
    assert {r.status_code for r in answers.values()} == {404}
    assert len({r.text for r in answers.values()}) == 1, "the three answers differ"


def test_an_expired_link_says_so_and_cannot_be_used(env: Env) -> None:
    token = env.create_user("ana")["setup_link"]["token"]
    env.advance(71 * 3600)
    assert env.browser().get(f"/auth/setup-link/{token}").status_code == 200
    env.advance(2 * 3600)
    for response in (
        env.browser().get(f"/auth/setup-link/{token}"),
        env.browser().post(f"/auth/setup-link/{token}", json={"password": PASSWORD}),
    ):
        assert response.status_code == 410
        assert response.json()["error"]["code"] == "setup_link_expired"
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM local_credentials") == 1  # only root has a password
    # An administrator (signed in again: the jump also ended their idle session) issues another; it works.
    admin = env.login("root")
    user_id = env.ctx.db.scalar("SELECT id FROM users WHERE username = 'ana'")
    new = admin.post(f"/users/{user_id}/setup-link").json()
    assert env.browser().post(f"/auth/setup-link/{new['token']}", json={"password": PASSWORD}).status_code == 200


def test_the_expiry_is_a_setting(tmp_path: Path) -> None:
    with open_env(tmp_path, setup_link_hours=1) as env:
        created = env.create_user("ana")
        row = env.ctx.db.one("SELECT created_at, expires_at FROM user_setup_links")
        assert row is not None
        from ragcentre.timeutil import parse_iso

        assert (parse_iso(row["expires_at"]) - parse_iso(row["created_at"])).total_seconds() == pytest.approx(
            3600, abs=5
        )
        assert created["setup_link"]["expires_at"] == row["expires_at"]


def test_a_reissued_link_replaces_the_old_one_and_keeps_its_grant(env: Env) -> None:
    team = env.create_team("a")
    created = env.create_user("ana", team["id"], "owner")
    old = created["setup_link"]["token"]
    reissued = env.admin.post(f"/users/{created['user']['id']}/setup-link")
    assert reissued.status_code == 201
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM user_setup_links WHERE used_at IS NULL") == 1
    assert env.browser().get(f"/auth/setup-link/{old}").status_code == 404
    page = env.browser().get(f"/auth/setup-link/{reissued.json()['token']}").json()
    assert (page["team_name"], page["role"]) == ("A", "owner")


def test_a_reissued_link_may_carry_a_different_grant(env: Env) -> None:
    a, b = env.create_team("a"), env.create_team("b")
    created = env.create_user("ana", a["id"], "viewer")
    new = env.admin.post(f"/users/{created['user']['id']}/setup-link", json={"team_id": b["id"], "role": "editor"})
    page = env.browser().get(f"/auth/setup-link/{new.json()['token']}").json()
    assert (page["team_name"], page["role"]) == ("B", "editor")


def test_a_weak_password_is_refused_and_the_link_survives(env: Env) -> None:
    token = env.create_user("ana")["setup_link"]["token"]
    weak = env.browser().post(f"/auth/setup-link/{token}", json={"password": "short"})
    assert weak.status_code == 422
    assert env.browser().get(f"/auth/setup-link/{token}").status_code == 200
    assert env.browser().post(f"/auth/setup-link/{token}", json={"password": PASSWORD}).status_code == 200


def test_two_concurrent_redemptions_yield_exactly_one(env: Env) -> None:
    team = env.create_team("a")
    token = env.create_user("ana", team["id"], "editor")["setup_link"]["token"]
    callers = [env.browser() for _ in range(6)]
    barrier = threading.Barrier(len(callers))
    results: list[int] = []

    def redeem(caller: object, password: str) -> None:
        barrier.wait()
        results.append(caller.post(f"/auth/setup-link/{token}", json={"password": password}).status_code)  # type: ignore[attr-defined]

    threads = [threading.Thread(target=redeem, args=(c, f"{PASSWORD}-{i}")) for i, c in enumerate(callers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [200] + [404] * (len(callers) - 1), results
    assert (
        env.ctx.db.scalar(
            "SELECT COUNT(*) FROM user_sessions WHERE user_id = (SELECT id FROM users WHERE username = 'ana')"
        )
        == 1
    )
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM team_memberships") == 1


def test_a_disabled_user_cannot_redeem(env: Env) -> None:
    created = env.create_user("ana")
    assert env.admin.patch(f"/users/{created['user']['id']}", json={"status": "disabled"}).status_code == 200
    response = env.browser().post(f"/auth/setup-link/{created['setup_link']['token']}", json={"password": PASSWORD})
    assert response.status_code == 404
    assert (
        env.ctx.db.scalar(
            "SELECT COUNT(*) FROM user_sessions WHERE user_id != (SELECT id FROM users WHERE username='root')"
        )
        == 0
    )


def test_a_link_for_a_user_with_a_password_resets_it_and_ends_their_sessions(env: Env) -> None:
    ana = env.onboard("ana")
    assert ana.get("/auth/me").status_code == 200
    user_id = env.ctx.db.scalar("SELECT id FROM users WHERE username = 'ana'")
    token = env.admin.post(f"/users/{user_id}/setup-link").json()["token"]
    fresh = env.browser()
    assert fresh.post(f"/auth/setup-link/{token}", json={"password": NEW_PASSWORD}).status_code == 200
    assert ana.get("/auth/me").status_code == 401, "an old session survived a password reset"
    assert env.browser().post("/auth/login", json={"username": "ana", "password": PASSWORD}).status_code == 401
    assert env.login("ana", NEW_PASSWORD).get("/auth/me").status_code == 200


def test_a_link_never_demotes_an_existing_member(env: Env) -> None:
    team = env.create_team("a")
    env.onboard("ana", team["id"], "owner")
    user_id = env.ctx.db.scalar("SELECT id FROM users WHERE username = 'ana'")
    token = env.admin.post(f"/users/{user_id}/setup-link", json={"team_id": team["id"], "role": "viewer"}).json()[
        "token"
    ]
    assert env.browser().post(f"/auth/setup-link/{token}", json={"password": NEW_PASSWORD}).status_code == 200
    assert env.ctx.db.scalar("SELECT role FROM team_memberships WHERE user_id = ?", (user_id,)) == "owner"


def test_the_public_link_routes_are_rate_limited_per_address(env: Env) -> None:
    prober = env.browser(client=("203.0.113.9", 1))
    statuses = [prober.get(f"/auth/setup-link/guess{i}").status_code for i in range(25)]
    assert statuses[:20] == [404] * 20
    assert set(statuses[20:]) == {429}
    assert env.browser(client=("198.51.100.1", 1)).get("/auth/setup-link/guess").status_code == 404


def test_the_token_is_stored_only_as_a_hash(env: Env) -> None:
    token = env.create_user("ana")["setup_link"]["token"]
    env.browser().post(f"/auth/setup-link/{token}", json={"password": PASSWORD})
    data = database_bytes(env)
    assert token.encode() not in data
    assert PASSWORD.encode() not in data


# ---- who may create users -------------------------------------------------------------------------


def test_only_a_platform_admin_creates_users(env: Env) -> None:
    team = env.create_team("a")
    owner = env.onboard("owner", team["id"], "owner")
    body = {"username": "mallory", "team_id": team["id"], "role": "owner"}
    assert owner.post("/users", json=body).status_code == 403
    assert owner.post("/users", json={"username": "root2", "is_platform_admin": True}).status_code == 403
    assert owner.get("/users").status_code == 403
    assert env.browser().post("/users", json=body).status_code == 401  # there is no public registration
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM users WHERE username IN ('mallory', 'root2')") == 0


def test_an_admin_can_make_another_admin_but_not_one_with_a_membership(env: Env) -> None:
    team = env.create_team("a")
    both = env.admin.post(
        "/users", json={"username": "boss", "is_platform_admin": True, "team_id": team["id"], "role": "viewer"}
    )
    assert both.status_code == 422
    boss = env.onboard("boss", is_platform_admin=True)
    assert boss.get("/auth/me").json()["is_platform_admin"] is True
    assert boss.get("/teams").status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"username": "ana", "team_id": "a"},
        {"username": "ana", "role": "viewer"},
        {"username": "x"},
        {"username": "Bad Name"},
    ],
)
def test_a_bad_form_creates_nothing(env: Env, body: dict[str, str]) -> None:
    env.create_team("a")
    before = env.ctx.db.scalar("SELECT COUNT(*) FROM users")
    assert env.admin.post("/users", json=body).status_code == 422
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM users") == before


def test_a_taken_username_is_a_conflict_and_a_missing_team_is_not_found(env: Env) -> None:
    env.create_user("ana")
    assert env.admin.post("/users", json={"username": "ANA"}).status_code == 409
    assert env.admin.post("/users", json={"username": "bob", "team_id": "nope", "role": "viewer"}).status_code == 404
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM users WHERE username = 'bob'") == 0


def test_the_user_list_and_detail(env: Env) -> None:
    team = env.create_team("a")
    env.onboard("ana", team["id"], "viewer")
    pending = env.create_user("bob")
    listed = env.admin.get("/users").json()["items"]
    assert [u["username"] for u in listed] == ["ana", "bob", "root"]
    by_name = {u["username"]: u for u in listed}
    assert by_name["ana"]["setup_pending"] is False and by_name["bob"]["setup_pending"] is True
    assert by_name["ana"]["memberships"][0]["role"] == "viewer"
    assert env.admin.get(f"/users/{pending['user']['id']}").json()["username"] == "bob"
    assert env.admin.get("/users/missing").status_code == 404
    assert "password" not in str(listed) and "token" not in str(listed)


def test_every_user_insert_names_is_platform_admin() -> None:
    import re

    root = Path(__file__).resolve().parent.parent / "src" / "ragcentre"
    inserts = [
        (path, m.group(0))
        for path in root.rglob("*.py")
        for m in re.finditer(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+users\b[^\"]*", path.read_text(), re.IGNORECASE)
    ]
    assert inserts, "expected to find the user inserts"
    for path, statement in inserts:
        assert "is_platform_admin" in statement, (
            f"{path} inserts a user without saying whether they are an administrator"
        )


def test_the_database_refuses_a_user_row_that_does_not_say(env: Env) -> None:
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        env.ctx.db.execute(
            "INSERT INTO users (id, username, display_name, status, auth_version, created_at, updated_at) "
            "VALUES ('u1', 'sneaky', '', 'active', 0, 'x', 'x')"
        )
