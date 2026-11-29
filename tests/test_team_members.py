"""Owners manage their own team's members, nobody else's, and a team never loses its last owner."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from users_support import Caller, Env, install_clock, open_env


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    with open_env(tmp_path, clock=install_clock(monkeypatch)) as e:
        yield e


class World:
    def __init__(self, env: Env) -> None:
        self.env = env
        self.a, self.b = env.create_team("a"), env.create_team("b")
        self.owner_a = env.onboard("ownera", self.a["id"], "owner")
        self.owner_b = env.onboard("ownerb", self.b["id"], "owner")
        self.viewer_a = env.onboard("viewera", self.a["id"], "viewer")
        self.free = env.onboard("freelance")  # a user with no team


@pytest.fixture
def w(env: Env) -> World:
    return World(env)


def _roles(caller: Caller, team: str) -> dict[str, str]:
    response = caller.get(f"/teams/{team}/members")
    assert response.status_code == 200, response.text
    return {m["username"]: m["role"] for m in response.json()["items"]}


def test_an_owner_adds_changes_and_removes_members_of_their_team(w: World) -> None:
    a = w.a["id"]
    assert w.owner_a.put(f"/teams/{a}/members/freelance", json={"role": "viewer"}).status_code == 200
    assert _roles(w.owner_a, a) == {"ownera": "owner", "viewera": "viewer", "freelance": "viewer"}
    changed = w.owner_a.put(f"/teams/{a}/members/freelance", json={"role": "editor"})
    assert changed.json()["role"] == "editor"
    assert w.free.get("/auth/me").json()["memberships"][0]["role"] == "editor"  # visible on their next call
    assert w.owner_a.delete(f"/teams/{a}/members/freelance").status_code == 204
    assert "freelance" not in _roles(w.owner_a, a)
    assert w.free.get("/auth/me").json()["memberships"] == []


def test_a_viewer_or_editor_cannot_manage_members(w: World) -> None:
    a = w.a["id"]
    assert w.viewer_a.get(f"/teams/{a}/members").status_code == 403
    assert w.viewer_a.put(f"/teams/{a}/members/freelance", json={"role": "viewer"}).status_code == 403
    assert w.viewer_a.delete(f"/teams/{a}/members/ownera").status_code == 403
    assert w.viewer_a.get(f"/teams/{a}/member-candidates", params={"q": "free"}).status_code == 403


def test_an_owner_of_a_cannot_reach_b(w: World) -> None:
    b = w.b["id"]
    before = _roles(w.owner_b, b)
    assert w.owner_a.get(f"/teams/{b}/members").status_code == 404
    assert w.owner_a.put(f"/teams/{b}/members/freelance", json={"role": "owner"}).status_code == 404
    assert w.owner_a.put(f"/teams/{b}/members/ownera", json={"role": "owner"}).status_code == 404
    assert w.owner_a.delete(f"/teams/{b}/members/ownerb").status_code == 404
    assert w.owner_a.get(f"/teams/{b}/member-candidates", params={"q": "free"}).status_code == 404
    assert _roles(w.owner_b, b) == before


def test_an_owner_cannot_make_a_platform_admin_or_see_global_users(w: World) -> None:
    a = w.a["id"]
    assert w.owner_a.get("/users").status_code == 403
    assert w.owner_a.post("/users", json={"username": "evil", "is_platform_admin": True}).status_code == 403
    assert w.owner_a.put(f"/teams/{a}/members/root", json={"role": "owner"}).status_code == 404
    assert w.env.ctx.db.scalar("SELECT COUNT(*) FROM users WHERE is_platform_admin = 1") == 1
    assert (
        w.owner_a.get("/users/" + w.env.ctx.db.scalar("SELECT id FROM users WHERE username='root'")).status_code == 403
    )


def test_a_platform_admin_manages_any_team(w: World) -> None:
    b = w.b["id"]
    assert w.env.admin.put(f"/teams/{b}/members/freelance", json={"role": "editor"}).status_code == 200
    assert _roles(w.env.admin, b)["freelance"] == "editor"


def test_an_unknown_user_or_role_is_refused(w: World) -> None:
    a = w.a["id"]
    assert w.owner_a.put(f"/teams/{a}/members/nobody", json={"role": "viewer"}).status_code == 404
    assert w.owner_a.put(f"/teams/{a}/members/freelance", json={"role": "god"}).status_code == 422
    assert w.owner_a.delete(f"/teams/{a}/members/nobody").status_code == 404
    assert w.owner_a.delete(f"/teams/{a}/members/freelance").status_code == 404  # not a member


# ---- candidates --------------------------------------------------------------------------------


def test_candidates_need_three_characters_and_show_two_fields(w: World) -> None:
    a = w.a["id"]
    assert w.owner_a.get(f"/teams/{a}/member-candidates", params={"q": "fr"}).status_code == 422
    assert w.owner_a.get(f"/teams/{a}/member-candidates", params={"q": "  f "}).status_code == 422
    found = w.owner_a.get(f"/teams/{a}/member-candidates", params={"q": "free"})
    assert found.status_code == 200
    assert found.json() == [{"username": "freelance", "display_name": "Freelance"}]


def test_candidates_leave_out_members_admins_and_other_teams_secrets(w: World) -> None:
    a = w.a["id"]
    hits = lambda q: [c["username"] for c in w.owner_a.get(f"/teams/{a}/member-candidates", params={"q": q}).json()]  # noqa: E731
    assert hits("viewera") == []  # already a member
    assert hits("root") == []  # administrators are never members
    assert hits("ownerb") == ["ownerb"]  # a person, but nothing about which team they are in
    assert (
        w.env.ctx.db.scalar(
            "SELECT COUNT(*) FROM team_memberships WHERE user_id = (SELECT id FROM users WHERE username='ownerb')"
        )
        == 1
    )
    assert "team" not in str(w.owner_a.get(f"/teams/{a}/member-candidates", params={"q": "ownerb"}).json())


def test_candidates_leave_out_disabled_people(w: World) -> None:
    a = w.a["id"]
    user_id = w.env.ctx.db.scalar("SELECT id FROM users WHERE username = 'freelance'")
    w.env.admin.patch(f"/users/{user_id}", json={"status": "disabled"})
    assert w.owner_a.get(f"/teams/{a}/member-candidates", params={"q": "freelance"}).json() == []


def test_candidate_wildcards_are_literal(w: World) -> None:
    a = w.a["id"]
    assert w.owner_a.get(f"/teams/{a}/member-candidates", params={"q": "%%%"}).json() == []
    assert w.owner_a.get(f"/teams/{a}/member-candidates", params={"q": "___"}).json() == []


def test_candidate_search_is_rate_limited_per_person(w: World) -> None:
    a = w.a["id"]
    codes = [w.owner_a.get(f"/teams/{a}/member-candidates", params={"q": "free"}).status_code for _ in range(35)]
    assert codes[:30] == [200] * 30
    assert set(codes[30:]) == {429}
    b = w.b["id"]
    assert w.owner_b.get(f"/teams/{b}/member-candidates", params={"q": "free"}).status_code == 200


# ---- the last owner ------------------------------------------------------------------------------


def test_the_last_owner_cannot_be_removed_or_demoted(w: World) -> None:
    a = w.a["id"]
    assert w.owner_a.delete(f"/teams/{a}/members/ownera").status_code == 409
    assert w.owner_a.put(f"/teams/{a}/members/ownera", json={"role": "editor"}).status_code == 409
    assert w.env.admin.delete(f"/teams/{a}/members/ownera").status_code == 409  # not even an administrator
    assert _roles(w.owner_a, a)["ownera"] == "owner"


def test_an_owner_can_leave_when_another_owner_remains(w: World) -> None:
    a = w.a["id"]
    assert w.owner_a.put(f"/teams/{a}/members/viewera", json={"role": "owner"}).status_code == 200
    assert w.owner_a.delete(f"/teams/{a}/members/ownera").status_code == 204
    assert w.owner_a.get(f"/teams/{a}/members").status_code == 404  # they no longer see the team
    assert _roles(w.viewer_a, a) == {"viewera": "owner"}


@pytest.mark.parametrize("how", ["remove", "demote", "mixed"])
def test_two_owners_cannot_both_leave_at_once(env: Env, how: str) -> None:
    team = env.create_team("a")
    first = env.onboard("first", team["id"], "owner")
    second = env.onboard("second", team["id"], "owner")
    barrier = threading.Barrier(2)
    codes: list[int] = []

    def act(caller: Caller, name: str, mode: str) -> None:
        barrier.wait()
        if mode == "remove":
            codes.append(caller.delete(f"/teams/{team['id']}/members/{name}").status_code)
        else:
            codes.append(caller.put(f"/teams/{team['id']}/members/{name}", json={"role": "viewer"}).status_code)

    modes = {"remove": ("remove", "remove"), "demote": ("demote", "demote"), "mixed": ("remove", "demote")}[how]
    threads = [
        threading.Thread(target=act, args=(first, "second", modes[0])),
        threading.Thread(target=act, args=(second, "first", modes[1])),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    owners = env.ctx.db.scalar(
        "SELECT COUNT(*) FROM team_memberships WHERE team_id = ? AND role = 'owner'", (team["id"],)
    )
    assert owners == 1, codes
    assert len([c for c in codes if c in (200, 204)]) == 1, codes  # the other sees a refusal
    assert 500 not in codes


def test_concurrent_removals_of_many_owners_leave_exactly_one(env: Env) -> None:
    team = env.create_team("a")
    names = [f"owner{i}" for i in range(5)]
    owners = {n: env.onboard(n, team["id"], "owner") for n in names}
    barrier = threading.Barrier(len(names))
    codes: dict[str, int] = {}

    def leave(name: str) -> None:
        barrier.wait()
        codes[name] = owners[name].delete(f"/teams/{team['id']}/members/{name}").status_code

    threads = [threading.Thread(target=leave, args=(n,)) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    remaining = env.ctx.db.scalar(
        "SELECT COUNT(*) FROM team_memberships WHERE team_id = ? AND role = 'owner'", (team["id"],)
    )
    assert remaining == 1, codes
    assert sorted(codes.values()).count(204) == 4
    assert 500 not in codes.values()


# ---- removal cuts access ----------------------------------------------------------------------


def test_removal_revokes_their_keys_for_that_team_and_their_access(env: Env) -> None:
    a, b = env.create_team("a"), env.create_team("b")
    keeper = env.onboard("keeper", a["id"], "owner")
    ana = env.onboard("ana", a["id"], "owner")
    env.admin.put(f"/teams/{b['id']}/members/ana", json={"role": "owner"})
    key_a = ana.post("/keys", json={"name": "ka", "scope": "full"}, team="a").json()["key"]
    key_b = ana.post("/keys", json={"name": "kb", "scope": "full"}, team="b").json()["key"]
    assert env.key(key_a).get("/corpora").status_code == 200

    assert keeper.delete(f"/teams/{a['id']}/members/ana").status_code == 204

    assert env.key(key_a).get("/corpora").status_code == 401, "a removed member's key still works"
    assert env.key(key_b).get("/corpora").status_code == 200, "removal from a must not touch b"
    assert ana.get("/corpora", team="a").status_code == 404
    assert ana.get("/corpora", team="b").status_code == 200
    assert [m["team_slug"] for m in ana.get("/auth/me").json()["memberships"]] == ["b"]


def test_removal_is_not_blocked_by_a_disabled_member(env: Env) -> None:
    team = env.create_team("a")
    owner = env.onboard("owner", team["id"], "owner")
    env.onboard("ana", team["id"], "viewer")
    user_id = env.ctx.db.scalar("SELECT id FROM users WHERE username = 'ana'")
    env.admin.patch(f"/users/{user_id}", json={"status": "disabled"})
    assert owner.delete(f"/teams/{team['id']}/members/ana").status_code == 204


def test_a_demotion_applies_on_the_next_call(env: Env) -> None:
    team = env.create_team("a")
    owner = env.onboard("owner", team["id"], "owner")
    ana = env.onboard("ana", team["id"], "owner")
    assert ana.get(f"/teams/{team['id']}/members").status_code == 200
    assert owner.put(f"/teams/{team['id']}/members/ana", json={"role": "viewer"}).status_code == 200
    assert ana.get(f"/teams/{team['id']}/members").status_code == 403


def test_members_listing_shape(env: Env) -> None:
    team = env.create_team("a")
    owner = env.onboard("owner", team["id"], "owner")
    items: list[dict[str, Any]] = owner.get(f"/teams/{team['id']}/members").json()["items"]
    assert [set(i) for i in items] == [{"username", "display_name", "role", "sources", "status", "since"}]
    assert items[0]["sources"] == ["local"]
