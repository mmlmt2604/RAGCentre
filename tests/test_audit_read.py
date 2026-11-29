"""Reading the audit log: who may, what they see, and how it pages and filters."""

from __future__ import annotations

from typing import Any

import pytest

from audit_support import mark
from ragcentre import audit
from ragcentre.audit import Action, Actor, Target
from ragcentre.hashing import new_id
from teams_support import World
from test_team_isolation import make_scene, uniq

pytestmark = pytest.mark.usefixtures("fresh_audit_limits")


def _events(w: World, who: str, path: str, **params: Any) -> Any:
    return w.call(who, "GET", path, params=params or None)


def _seed(w: World, team: str | None, n: int, action: Action = Action.CORPUS_UPDATE, **kw: Any) -> list[int]:
    ids: list[int] = []
    for _ in range(n):
        assert audit.record(
            w.ctx,
            kw.get("actor", Actor.session(w.users["a_owner"])),
            action,
            team_id=team,
            target=Target(kind, new_id()) if (kind := audit.spec_for(action).target) is not None else None,
        )
        ids.append(int(w.ctx.db.scalar("SELECT MAX(id) FROM audit_events")))
    return ids


def test_an_owner_reads_their_teams_audit_and_only_that(audit_world: World) -> None:
    w = audit_world
    a, b = w.teams["a"]["id"], w.teams["b"]["id"]
    scene = make_scene(w, "a", run=False)
    assert (
        w.call("a_editor", "PATCH", f"/v1/corpora/{scene.ids['corpus_id']}", json={"name": uniq("n")}).status_code
        == 200
    )
    _seed(w, b, 2)
    _seed(w, None, 1, Action.SYSTEM_GC)
    response = _events(w, "a_owner", f"/v1/teams/{a}/audit", limit=500)
    assert response.status_code == 200
    items = response.json()["items"]
    assert items and {i["team_id"] for i in items} == {a}
    assert any(i["action"] == "corpus.update" and i["actor_id"] == w.users["a_editor"] for i in items)
    assert set(items[0]) == {
        "id",
        "at",
        "actor_kind",
        "actor_id",
        "team_id",
        "action",
        "target_type",
        "target_id",
        "outcome",
        "key_creator_user_id",
        "key_scope",
    }


def test_another_teams_owner_gets_404_and_a_viewer_or_editor_gets_403(audit_world: World) -> None:
    w = audit_world
    a = w.teams["a"]["id"]
    for path in (f"/v1/teams/{a}/audit", f"/v1/teams/{a}/query-counts"):
        assert _events(w, "b_owner", path).status_code == 404
        assert _events(w, "nobody", path).status_code == 404
        assert _events(w, "a_viewer", path).status_code == 403
        assert _events(w, "a_editor", path).status_code == 403
        assert _events(w, "key_a_full", path).status_code == 403
        assert _events(w, "key_a_read", path).status_code == 403
        assert _events(w, "anonymous", path).status_code == 401
    missing = _events(w, "b_owner", "/v1/teams/missing-team/audit")
    other = _events(w, "b_owner", f"/v1/teams/{a}/audit")
    assert missing.status_code == other.status_code == 404
    assert missing.json()["error"]["message"].replace("missing-team", "<id>") == other.json()["error"][
        "message"
    ].replace(a, "<id>")


def test_a_platform_admin_reads_every_team_and_the_rows_that_belong_to_none(audit_world: World) -> None:
    w = audit_world
    a, b = w.teams["a"]["id"], w.teams["b"]["id"]
    _seed(w, None, 2, Action.SYSTEM_CACHE_CLEAR)
    assert _events(w, "admin", f"/v1/teams/{a}/audit").status_code == 200
    everything = _events(w, "admin", "/v1/audit", limit=500).json()["items"]
    assert {None, a, b} <= {i["team_id"] for i in everything}
    only_b = _events(w, "admin", "/v1/audit", team_id=b, limit=500).json()["items"]
    assert only_b and {i["team_id"] for i in only_b} == {b}
    # a team's own route never shows a row that has no team
    assert None not in {i["team_id"] for i in _events(w, "a_owner", f"/v1/teams/{a}/audit", limit=500).json()["items"]}


def test_the_platform_wide_log_is_for_platform_administrators_only(audit_world: World) -> None:
    w = audit_world
    for who in ("a_owner", "a_editor", "a_viewer", "b_owner", "nobody"):
        assert _events(w, who, "/v1/audit").status_code == 403, who
    for who in ("key_a_full", "key_a_read"):
        assert _events(w, who, "/v1/audit").status_code == 403, who
    assert _events(w, "anonymous", "/v1/audit").status_code == 401


def test_newest_first_paged_without_gaps_or_repeats(audit_world: World) -> None:
    w = audit_world
    a = w.teams["a"]["id"]
    ids = _seed(w, a, 25)
    seen: list[int] = []
    cursor: str | None = None
    for _ in range(100):
        params: dict[str, Any] = {"limit": 7}
        if cursor:
            params["cursor"] = cursor
        body = _events(w, "a_owner", f"/v1/teams/{a}/audit", **params).json()
        assert len(body["items"]) <= 7
        seen += [i["id"] for i in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert seen == sorted(seen, reverse=True) and len(seen) == len(set(seen))
    assert set(ids) <= set(seen)
    assert _events(w, "a_owner", f"/v1/teams/{a}/audit", cursor="nope").status_code == 422


def test_filters_by_action_actor_kind_and_time_range(audit_world: World) -> None:
    w = audit_world
    a = w.teams["a"]["id"]
    key = new_id()
    _seed(w, a, 2, Action.DOCUMENT_DELETE, actor=Actor.key(key))
    _seed(w, a, 1, Action.CORPUS_UPDATE, actor=Actor.session(w.users["a_editor"]))
    by_action = _events(w, "a_owner", f"/v1/teams/{a}/audit", action="document.delete", limit=500).json()["items"]
    assert by_action and {i["action"] for i in by_action} == {"document.delete"}
    by_actor = _events(w, "a_owner", f"/v1/teams/{a}/audit", actor_id=key, limit=500).json()["items"]
    assert len(by_actor) == 2 and {i["actor_kind"] for i in by_actor} == {"key"}
    by_kind = _events(w, "a_owner", f"/v1/teams/{a}/audit", actor_kind="key", limit=500).json()["items"]
    assert by_kind and {i["actor_kind"] for i in by_kind} == {"key"}
    assert _events(w, "a_owner", f"/v1/teams/{a}/audit", actor_kind="robot").status_code == 422
    w.ctx.db.execute("UPDATE audit_events SET at = '2001-01-01T00:00:00.000000Z' WHERE actor_id = ?", (key,))
    old = _events(w, "a_owner", f"/v1/teams/{a}/audit", until="2002-01-01T00:00:00Z", limit=500).json()["items"]
    assert {i["actor_id"] for i in old} == {key}
    recent = _events(w, "a_owner", f"/v1/teams/{a}/audit", since="2002-01-01T00:00:00Z", limit=500).json()["items"]
    assert recent and key not in {i["actor_id"] for i in recent}


def test_a_read_changes_nothing_and_is_not_itself_an_event(audit_world: World) -> None:
    w = audit_world
    before = mark(w)
    assert _events(w, "a_owner", f"/v1/teams/{w.teams['a']['id']}/audit").status_code == 200
    assert _events(w, "admin", "/v1/audit").status_code == 200
    assert mark(w) == before


def test_query_counts_for_owners_and_admins(audit_world: World) -> None:
    w = audit_world
    a, b = w.teams["a"]["id"], w.teams["b"]["id"]
    w.ctx.db.execute("DELETE FROM team_query_counts")
    for team, hour, kind, count in (
        (a, "2026-11-28T09", "session", 5),
        (a, "2026-11-28T09", "key", 2),
        (a, "2026-11-28T10", "key", 1),
        (b, "2026-11-28T10", "key", 99),
    ):
        w.ctx.db.execute("INSERT INTO team_query_counts VALUES (?, ?, ?, ?)", (team, hour, kind, count))
    body = _events(w, "a_owner", f"/v1/teams/{a}/query-counts").json()
    assert [(i["hour"], i["principal_kind"], i["count"]) for i in body["items"]] == [
        ("2026-11-28T10", "key", 1),
        ("2026-11-28T09", "key", 2),
        ("2026-11-28T09", "session", 5),
    ]
    assert {i["team_id"] for i in body["items"]} == {a}
    since = _events(w, "admin", f"/v1/teams/{a}/query-counts", since="2026-11-28T10:00:00Z").json()["items"]
    assert [(i["hour"], i["count"]) for i in since] == [("2026-11-28T10", 1)]
    until = _events(w, "admin", f"/v1/teams/{a}/query-counts", until="2026-11-28T10").json()["items"]
    assert {i["hour"] for i in until} == {"2026-11-28T09"}
