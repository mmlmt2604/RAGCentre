"""Denied calls are recorded with the attempted resource's team, capped per principal, and never change a response."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from audit_support import mark, one_row, rows_after
from ragcentre.hashing import new_id
from teams_support import World, set_team_status
from test_team_isolation import Scene, make_scene

pytestmark = pytest.mark.usefixtures("fresh_audit_limits")


# ---- denied calls -----------------------------------------------------------------------------------

UPLOAD = "POST /v1/corpora/{corpus_id}/documents"


def denied_rows(w: World, after: int) -> list[dict[str, Any]]:
    return [r for r in rows_after(w, after) if r["action"] == "denied"]


def test_a_viewer_who_cannot_write_is_recorded_with_the_attempted_teams_id(audit_world: World) -> None:
    w = audit_world
    scene = make_scene(w, "a", run=False)
    before = mark(w)
    r = w.call("a_viewer", "POST", f"/v1/corpora/{scene.ids['corpus_id']}/documents",
               files={"file": ("x.md", b"# x", "text/markdown")})  # fmt: skip
    assert r.status_code == 403
    row = one_row(w, before)
    assert (row["action"], row["actor_kind"], row["actor_id"], row["team_id"], row["outcome"]) == (
        "denied", "session", w.users["a_viewer"], w.teams["a"]["id"], "forbidden")  # fmt: skip
    assert (row["target_type"], row["target_id"]) == ("route", UPLOAD)


@pytest.mark.parametrize(
    ("who", "build", "status", "outcome", "team"),
    [
        ("b_owner", lambda s: ("GET", f"/v1/corpora/{s.ids['corpus_id']}", None), 404, "not_found", "a"),
        ("b_owner", lambda s: ("GET", "/v1/corpora", "a"), 404, "not_found", "a"),
        ("key_b_full", lambda s: ("GET", "/v1/corpora", "a"), 400, "team_conflict", "a"),
        ("key_b_full", lambda s: ("GET", f"/v1/corpora/{s.ids['corpus_id']}", None), 404, "not_found", "a"),
        ("key_a_read", lambda s: ("PATCH", f"/v1/corpora/{s.ids['corpus_id']}", None), 403, "read_only_token", None),
        ("a_owner", lambda s: ("GET", "/v1/teams", None), 403, "forbidden", None),
        ("a_owner", lambda s: ("GET", "/v1/corpora", "no-such-team"), 404, "not_found", None),
        ("a_viewer", lambda s: ("POST", "/v1/keys", "a"), 403, "forbidden", "a"),
        ("nobody", lambda s: ("GET", f"/v1/corpora/{s.ids['corpus_id']}", None), 404, "not_found", "a"),
    ],
)
def test_denied_calls_are_recorded_by_cause(
    audit_world: World, who: str, build: Any, status: int, outcome: str, team: str | None
) -> None:
    w = audit_world
    scene = make_scene(w, "a", run=False)
    method, path, header_team = build(scene)
    before = mark(w)
    r = w.call(who, method, path, team=header_team, json={"name": "x", "scope": "read"})
    assert r.status_code == status, r.text
    row = one_row(w, before)
    assert row["action"] == "denied" and row["outcome"] == outcome, row
    assert row["team_id"] == (w.teams[team]["id"] if team else None), row
    user = w.users.get(who)
    assert (row["actor_kind"], row["actor_id"]) == (
        ("session", user) if user else ("key", w.ctx.db.scalar("SELECT id FROM api_keys WHERE name = ?", (who[4:].replace("_", "-"),)))
    )  # fmt: skip


def test_an_archived_team_refusal_is_recorded(audit_world: World) -> None:
    w = audit_world
    scene = make_scene(w, "a", run=False)
    set_team_status(w.ctx, w.teams["a"]["id"], "archived")
    try:
        before = mark(w)
        assert w.call("a_owner", "GET", f"/v1/corpora/{scene.ids['corpus_id']}").status_code == 403
        row = one_row(w, before)
        assert (row["action"], row["outcome"], row["team_id"]) == ("denied", "team_archived", w.teams["a"]["id"])
    finally:
        set_team_status(w.ctx, w.teams["a"]["id"], "active")


def test_unauthenticated_missing_and_allowed_calls_write_no_denied_row(audit_world: World) -> None:
    w = audit_world
    scene = make_scene(w, "a", run=False)
    corpus = scene.ids["corpus_id"]
    before = mark(w)
    assert w.call("anonymous", "GET", f"/v1/corpora/{corpus}").status_code == 401
    assert w.call("key_unknown", "GET", f"/v1/corpora/{corpus}").status_code == 401
    assert w.client.get(f"/v1/corpora/{corpus}", headers={"Authorization": "Bearer made-up"}).status_code == 401
    assert w.call("a_owner", "GET", f"/v1/corpora/{new_id()}").status_code == 404  # missing, not refused
    assert w.call("a_owner", "GET", f"/v1/corpora/{corpus}").status_code == 200
    assert w.call("a_viewer", "GET", f"/v1/corpora/{corpus}").status_code == 200
    assert rows_after(w, before) == []


def test_denied_rows_are_capped_per_principal_under_500_calls(audit_world: World) -> None:
    w = audit_world
    scene = make_scene(w, "a", run=False)
    before = mark(w)
    codes = {
        w.call("a_viewer", "PATCH", f"/v1/corpora/{scene.ids['corpus_id']}", json={"name": "x"}).status_code
        for _ in range(500)
    }
    assert codes == {403}
    rows = denied_rows(w, before)
    assert len(rows) == w.ctx.settings.audit_denied_per_minute == 30
    assert {r["actor_id"] for r in rows} == {w.users["a_viewer"]}
    # another principal is still recorded while the first is capped
    before = mark(w)
    assert w.call("a_and_b", "PATCH", f"/v1/corpora/{scene.ids['corpus_id']}", json={"name": "x"}).status_code == 403
    assert len(denied_rows(w, before)) == 1


def _answer(w: World, who: str, scene: Scene) -> tuple[int, bytes, list[tuple[str, str]]]:
    r = w.call(who, "PATCH", f"/v1/corpora/{scene.ids['corpus_id']}", json={"name": "x"})
    return r.status_code, r.content, sorted(r.headers.items())


def test_a_failing_audit_write_changes_no_response(audit_world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w = audit_world
    scene = make_scene(w, "a", run=False)
    healthy = [_answer(w, who, scene) for who in ("a_viewer", "b_owner", "key_a_read", "key_b_full")]
    assert [h[0] for h in healthy] == [403, 404, 403, 404]
    original = w.ctx.db.execute

    def flaky(sql: str, params: Any = ()) -> Any:
        if "audit_events" in sql or "team_query_counts" in sql:
            raise sqlite3.OperationalError("database is locked")
        return original(sql, params)

    monkeypatch.setattr(w.ctx.db, "execute", flaky)
    before = mark(w)
    broken = [_answer(w, who, scene) for who in ("a_viewer", "b_owner", "key_a_read", "key_b_full")]
    assert broken == healthy, "status, body and headers of a denied call must not depend on the audit write"
    created = w.call("a_owner", "POST", "/v1/keys", team="a", json={"name": "still-works", "scope": "read"})
    assert created.status_code == 201 and w.ctx.db.scalar("SELECT 1 FROM api_keys WHERE name = 'still-works'")
    queried = w.call("a_viewer", "POST", f"/v1/corpora/{scene.ids['corpus_id']}/query",
                     json={"query": "x", "pipeline_id": scene.ids["pipeline_id"]})  # fmt: skip
    assert queried.status_code == 200  # a failing counter does not fail a query
    monkeypatch.undo()
    assert rows_after(w, before) == []
