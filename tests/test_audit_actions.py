"""Each audited action writes one row with the right actor and team."""

from __future__ import annotations

import re  # noqa: F401
from typing import Any

import pytest
from fastapi.testclient import TestClient

from audit_support import (
    ID,
    NEW,
    NEW_PASSWORD,
    PASSWORD,
    PROVIDER_SECRET,
    database_bytes,
    mark,
    one_row,
    rows_after,
    tables_text,
)
from ragcentre.accounts.passwords import hash_password
from ragcentre.api.app import create_app
from ragcentre.hashing import new_id
from ragcentre.timeutil import now_iso
from teams_support import World, add_member
from test_m6_ingestion import _pipeline
from test_team_isolation import make_scene, uniq

pytestmark = pytest.mark.usefixtures("fresh_audit_limits")


# ---- every audited action writes one row ------------------------------------------------------------


def test_each_audited_action_writes_one_row_with_the_actor_and_team(audit_world: World) -> None:
    w = audit_world
    a = w.teams["a"]["id"]
    admin = w.users["admin"]
    scene = make_scene(w, "a")
    disposable = make_scene(w, "a", run=False)
    canary_keys: list[str] = []

    def step(
        action: str,
        who: str,
        method: str,
        path: str,
        *,
        team: str | None = None,
        status: tuple[int, ...] = (200, 201, 202, 204),
        row_team: str | None,
        target: tuple[str, str] | None,
        **kwargs: Any,
    ) -> Any:
        before = mark(w)
        response = w.call(who, method, path, team=team, **kwargs)
        assert response.status_code in status, (action, response.status_code, response.text[:300])
        row = one_row(w, before)
        kind = "key" if who.startswith("key_") else "session"
        assert row["action"] == action, row
        assert (row["actor_kind"], row["team_id"], row["outcome"]) == (kind, row_team, "ok"), row
        want = target or (None, None)
        assert row["target_type"] == want[0] and (want[1] is NEW or row["target_id"] == want[1]), row
        if want[1] is NEW:
            assert row["target_id"] is not None and ID.fullmatch(row["target_id"]), row
        if kind == "session":
            assert row["actor_id"] == w.users[who], row
        return response

    # keys
    created = step("key.create", "a_owner", "POST", "/v1/keys", team="a", json={"name": "ci", "scope": "full"},
                   row_team=a, target=("key", NEW), status=(201,)).json()  # fmt: skip
    canary_keys.append(created["key"])
    assert (
        w.ctx.db.scalar("SELECT target_id FROM audit_events WHERE action = 'key.create' ORDER BY id DESC")
        == (created["id"])
    )
    step("key.revoke", "a_owner", "DELETE", f"/v1/keys/{created['id']}", row_team=a, target=("key", created["id"]))

    # corpora and pipelines
    corpus = scene.ids["corpus_id"]
    made = step("corpus.create", "a_editor", "POST", "/v1/corpora", team="a", json={"name": uniq("c")},
                row_team=a, target=("corpus", NEW), status=(201,))  # fmt: skip
    step("corpus.update", "a_editor", "PATCH", f"/v1/corpora/{made.json()['id']}", json={"name": uniq("r")},
         row_team=a, target=("corpus", made.json()["id"]))  # fmt: skip
    step("corpus.update", "a_editor", "PATCH", f"/v1/corpora/{corpus}/metadata-schema", json={"fields": {}},
         row_team=a, target=("corpus", corpus))  # fmt: skip
    step("corpus.update", "a_editor", "PUT", f"/v1/corpora/{corpus}/active-pipeline",
         json={"pipeline_id": scene.ids["pipeline_id"]}, row_team=a, target=("corpus", corpus))  # fmt: skip
    config = _pipeline()
    config["name"] = uniq("p")
    step("pipeline.create", "a_editor", "POST", f"/v1/corpora/{corpus}/pipelines", json=config,
                        row_team=a, target=("pipeline", NEW), status=(201,))  # fmt: skip
    before = mark(w)
    assert w.call("a_editor", "POST", f"/v1/corpora/{corpus}/pipelines", params={"dry_run": "true"}, json=config
                  ).status_code == 200  # fmt: skip
    assert rows_after(w, before) == []
    step("pipeline.retry_failed", "a_editor", "POST", f"/v1/pipelines/{scene.ids['pipeline_id']}/retry-failed",
         row_team=a, target=("pipeline", scene.ids["pipeline_id"]))  # fmt: skip
    started = step("eval_run.create", "a_editor", "POST", "/v1/eval/runs",
                   json={"dataset_id": scene.ids["dataset_id"], "pipeline_ids": [scene.ids["pipeline_id"]],
                         "k_values": [1]}, row_team=a, target=("eval_run", NEW), status=(201,))  # fmt: skip
    assert (
        w.ctx.db.scalar("SELECT target_id FROM audit_events WHERE action = 'eval_run.create' ORDER BY id DESC")
        == started.json()["id"]
    )
    step("node_run.retry", "a_editor", "POST", f"/v1/node-runs/{scene.ids['run_id']}/retry", row_team=a,
         target=("node_run", str(scene.ids["run_id"])))  # fmt: skip
    step("eval_dataset.delete", "a_editor", "DELETE", f"/v1/eval/datasets/{disposable.ids['dataset_id']}",
         row_team=a, target=("eval_dataset", disposable.ids["dataset_id"]))  # fmt: skip
    step("document.delete", "a_editor", "DELETE", f"/v1/documents/{disposable.ids['document_id']}", row_team=a,
         target=("document", disposable.ids["document_id"]))  # fmt: skip
    step("pipeline.archive", "a_editor", "POST", f"/v1/pipelines/{scene.ids['other_pipeline_id']}/archive",
         row_team=a, target=("pipeline", scene.ids["other_pipeline_id"]))  # fmt: skip

    # a key is an actor too
    key_row = step("corpus.update", "key_a_full", "PATCH", f"/v1/corpora/{corpus}", json={"name": uniq("k")},
                   row_team=a, target=("corpus", corpus))  # fmt: skip
    assert key_row.status_code == 200
    key_id = w.ctx.db.scalar("SELECT actor_id FROM audit_events WHERE actor_kind = 'key' ORDER BY id DESC")
    assert key_id == w.ctx.db.scalar("SELECT id FROM api_keys WHERE name = 'a-full'")

    # providers belong to the platform, so these rows have no team
    provider = step("provider.create", "admin", "POST", "/v1/providers", team="a",
                    json={"name": "emb", "kind": "embedder", "type": "openai_compatible",
                          "config": {"base_url": "https://example.test/v1", "model": "m"}},
                    row_team=None, target=("provider", NEW), status=(201,)).json()  # fmt: skip
    pid = provider["id"]
    step("provider.update", "admin", "PATCH", f"/v1/providers/{pid}",
         json={"config": {"base_url": "https://example.test/v2", "model": "m"}}, row_team=None,
         target=("provider", pid))  # fmt: skip
    step("provider.secret_set", "admin", "PUT", f"/v1/providers/{pid}/secrets/api_key",
         json={"value": PROVIDER_SECRET}, row_team=None, target=("provider", pid))  # fmt: skip
    step("provider.secret_delete", "admin", "DELETE", f"/v1/providers/{pid}/secrets/api_key", row_team=None,
         target=("provider", pid))  # fmt: skip
    step("provider.delete", "admin", "DELETE", f"/v1/providers/{pid}", row_team=None, target=("provider", pid))

    # teams
    before = mark(w)
    team_id = w.call("admin", "POST", "/v1/teams", json={"name": uniq("Audited")}).json()["id"]
    row = one_row(w, before)
    assert (row["action"], row["team_id"], row["target_type"], row["target_id"]) == (
        "team.create",
        team_id,
        "team",
        team_id,
    )
    assert row["actor_id"] == admin
    for body, action in (
        ({"name": uniq("Renamed")}, "team.update"),
        ({"status": "archived"}, "team.archive"),
        ({"status": "active"}, "team.unarchive"),
    ):
        step(action, "admin", "PATCH", f"/v1/teams/{team_id}", json=body, row_team=team_id, target=("team", team_id))

    # maintenance: a dry run changes nothing and is not an event
    before = mark(w)
    assert w.call("admin", "POST", "/v1/admin/gc", json={"dry_run": True}).status_code == 200
    assert rows_after(w, before) == []
    step("system.gc", "admin", "POST", "/v1/admin/gc", json={"dry_run": False}, row_team=None, target=None)
    step("system.cache_clear", "admin", "POST", "/v1/admin/cache/clear", json={"transforms": True}, row_team=None,
         target=None)  # fmt: skip

    # nothing above put a credential, a key, a query or content in a row
    text = tables_text(w)
    for canary in (PROVIDER_SECRET, *canary_keys):
        assert canary not in text


def test_a_session_login_failure_logout_and_password_change(audit_world: World) -> None:
    w = audit_world
    user = new_id()
    now = now_iso()
    w.ctx.db.execute(
        "INSERT INTO users (id, username, display_name, status, is_platform_admin, auth_version, created_at, "
        "updated_at) VALUES (?, 'pw_user', 'pw', 'active', 0, 0, ?, ?)",
        (user, now, now),
    )
    w.ctx.db.execute(
        "INSERT INTO local_credentials (user_id, password_hash, password_changed_at) VALUES (?, ?, ?)",
        (user, hash_password(PASSWORD), now),
    )
    add_member(w.ctx, w.teams["a"]["id"], user, "viewer")
    with TestClient(create_app(w.ctx)) as browser:
        before = mark(w)
        wrong = browser.post("/v1/auth/login", json={"username": "pw_user", "password": NEW_PASSWORD})
        assert wrong.status_code == 401
        row = one_row(w, before)
        assert (row["action"], row["actor_kind"], row["actor_id"], row["team_id"], row["outcome"]) == (
            "auth.login_failed", "anonymous", None, None, "invalid_credentials")  # fmt: skip
        assert (row["target_type"], row["target_id"]) == ("user", user)

        before = mark(w)
        assert browser.post("/v1/auth/login", json={"username": "nobody-here", "password": PASSWORD}).status_code == 401
        row = one_row(w, before)
        assert (row["action"], row["target_type"], row["target_id"]) == ("auth.login_failed", None, None)

        before = mark(w)
        ok = browser.post("/v1/auth/login", json={"username": "pw_user", "password": PASSWORD})
        assert ok.status_code == 200
        row = one_row(w, before)
        assert (row["action"], row["actor_kind"], row["actor_id"], row["team_id"]) == (
            "auth.login", "session", user, None)  # fmt: skip
        csrf = {"X-RAGCentre-CSRF": ok.json()["csrf"]}

        before = mark(w)
        changed = browser.post(
            "/v1/auth/password",
            json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
            headers=csrf,
        )
        assert changed.status_code == 204
        row = one_row(w, before)
        assert (row["action"], row["actor_id"], row["target_type"], row["target_id"]) == (
            "auth.password_change", user, "user", user)  # fmt: skip

        again = browser.post("/v1/auth/login", json={"username": "pw_user", "password": NEW_PASSWORD})
        assert again.status_code == 200
        before = mark(w)
        assert browser.post("/v1/auth/logout", headers={"X-RAGCentre-CSRF": again.json()["csrf"]}).status_code == 204
        row = one_row(w, before)
        assert (row["action"], row["actor_kind"], row["actor_id"], row["team_id"]) == (
            "auth.logout", "session", user, None)  # fmt: skip

    text = tables_text(w)
    assert PASSWORD not in text and NEW_PASSWORD not in text and "pw_user" not in text and "nobody-here" not in text
    stored = database_bytes(w)
    assert PASSWORD.encode() not in stored and NEW_PASSWORD.encode() not in stored
