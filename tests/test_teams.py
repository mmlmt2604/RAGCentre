"""Teams: schema shape, corpus ownership, per-team names, team selection, /teams and first-run setup."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragcentre.api import authz
from ragcentre.api.app import create_app
from ragcentre.api.principal import Principal
from ragcentre.context import AppContext, open_context
from ragcentre.errors import NotFound
from ragcentre.settings import Settings
from ragcentre.teams import create_team
from teams_support import add_member, seed_user

PASSWORD = "correct-horse-battery-staple"
HEADER = "X-RAGCentre-Team-ID"


def _team(client: TestClient, name: str, slug: str | None = None) -> dict[str, Any]:
    resp = client.post("/v1/teams", json={"name": name, **({"slug": slug} if slug else {})})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _corpus(client: TestClient, name: str, team: str | None = None) -> Any:
    return client.post("/v1/corpora", json={"name": name}, headers={HEADER: team} if team else {})


@pytest.fixture
def two_teams(client: TestClient) -> dict[str, dict[str, Any]]:
    """The fixture's team ``main`` and a second team ``b``."""
    teams = {t["slug"]: t for t in client.get("/v1/teams").json()["items"]}
    teams["b"] = _team(client, "Team B", "b")
    return teams


# ---- schema ---------------------------------------------------------------------------------------


def test_fresh_database_has_not_null_team_ownership_and_per_team_names(ctx: AppContext) -> None:
    columns = {r["name"]: r for r in ctx.db.all("PRAGMA table_info(corpora)")}
    assert columns["team_id"]["notnull"] == 1
    assert [r["table"] for r in ctx.db.all("PRAGMA foreign_key_list(corpora)") if r["from"] == "team_id"] == ["teams"]
    unique = [
        [i["name"] for i in ctx.db.all(f"PRAGMA index_info({idx['name']})")]
        for idx in ctx.db.all("PRAGMA index_list(corpora)")
        if idx["unique"]
    ]
    assert ["team_id", "name"] in unique
    assert any(i["name"] == "corpora_team" for i in ctx.db.all("PRAGMA index_list(corpora)"))
    assert {"id", "name", "slug", "status", "external_group", "external_default_role", "external_allow_owner",
            "created_at"} <= {r["name"] for r in ctx.db.all("PRAGMA table_info(teams)")}  # fmt: skip
    assert ctx.db.scalar("SELECT COUNT(*) FROM teams WHERE slug = 'default'") == 0


def test_database_refuses_a_corpus_without_a_real_team(ctx: AppContext) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        ctx.db.execute(
            "INSERT INTO corpora (id, team_id, name, metadata_schema, created_at) VALUES ('c', 'nope', 'x', '{}', 'now')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        ctx.db.execute("INSERT INTO corpora (id, name, metadata_schema, created_at) VALUES ('c', 'x', '{}', 'now')")


def test_provider_names_are_unique_per_owner(ctx: AppContext) -> None:
    a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]

    def add(provider_id: str, name: str, team_id: str | None) -> None:
        ctx.db.execute(
            "INSERT INTO providers (id, name, team_id, kind, type, config, fingerprint, created_at, updated_at) "
            "VALUES (?, ?, ?, 'parser', 't', '{}', 'f', 'now', 'now')",
            (provider_id, name, team_id),
        )

    add("p1", "shared-name", a)
    add("p2", "shared-name", b)  # another team may reuse the name
    add("p3", "shared-name", None)  # and so may the platform
    for provider_id, team_id in (("p4", a), ("p5", None)):
        with pytest.raises(sqlite3.IntegrityError):
            add(provider_id, "shared-name", team_id)
    assert ctx.providers.by_name("builtin-text") is not None
    assert ctx.db.scalar("SELECT COUNT(*) FROM providers WHERE team_id IS NOT NULL AND name = 'builtin-text'") == 0


# ---- resolvers ------------------------------------------------------------------------------------


def _seed_chain(ctx: AppContext, team_id: str, tag: str) -> dict[str, str | int]:
    """One row of every corpus-scoped kind under a new corpus of ``team_id``."""
    ids: dict[str, str | int] = {
        k: f"{k}-{tag}" for k in ("corpus", "document", "pipeline", "dataset", "eval_run", "chunk")
    }
    ctx.db.execute(
        "INSERT INTO corpora (id, team_id, name, metadata_schema, created_at) VALUES (?, ?, ?, '{}', 'now')",
        (ids["corpus"], team_id, f"corpus-{tag}"),
    )
    ctx.db.execute(
        "INSERT INTO documents (id, corpus_id, filename, mime_type, size_bytes, content_sha256, metadata, attributes,"
        " status, created_at, updated_at) VALUES (?, ?, 'f.txt', 'text/plain', 1, 'x', '{}', '{}', 'active', 'now', 'now')",
        (ids["document"], ids["corpus"]),
    )
    ctx.db.execute(
        "INSERT INTO pipelines (id, corpus_id, name, config, resolved, fingerprint, created_at) "
        "VALUES (?, ?, 'p', '{}', '{}', 'fp', 'now')",
        (ids["pipeline"], ids["corpus"]),
    )
    ctx.db.execute(
        "INSERT INTO eval_datasets (id, corpus_id, name, created_at) VALUES (?, ?, 'd', 'now')",
        (ids["dataset"], ids["corpus"]),
    )
    ctx.db.execute(
        "INSERT INTO eval_runs (id, dataset_id, config, status, created_at) VALUES (?, ?, '{}', 'finished', 'now')",
        (ids["eval_run"], ids["dataset"]),
    )
    ctx.db.execute(
        "INSERT INTO chunks (id, chunk_node_fp, document_id, ordinal, text, heading_path, block_ids, metadata) "
        "VALUES (?, 'cfp', ?, 0, 't', '[]', '[]', '{}')",
        (ids["chunk"], ids["document"]),
    )
    ctx.db.execute(
        "INSERT INTO node_runs (corpus_id, document_id, node_fp, doc_revision, status, run_after) "
        "VALUES (?, ?, 'nfp', 1, 'pending', 'now')",
        (ids["corpus"], ids["document"]),
    )
    ids["node_run"] = int(ctx.db.scalar("SELECT id FROM node_runs WHERE document_id = ?", (ids["document"],)))
    return ids


def test_team_of_resolvers_walk_up_to_the_owning_team(ctx: AppContext) -> None:
    a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
    in_a, in_b = _seed_chain(ctx, a, "a"), _seed_chain(ctx, b, "b")
    for ids, team in ((in_a, a), (in_b, b)):
        assert authz.team_of_corpus(ctx, str(ids["corpus"])) == team
        assert authz.team_of_document(ctx, str(ids["document"])) == team
        assert authz.team_of_pipeline(ctx, str(ids["pipeline"])) == team
        assert authz.team_of_dataset(ctx, str(ids["dataset"])) == team
        assert authz.team_of_run(ctx, ids["node_run"], "node") == team
        assert authz.team_of_run(ctx, str(ids["eval_run"]), "eval") == team
        assert authz.team_of_chunk(ctx, str(ids["chunk"])) == team


def test_team_of_resolvers_return_none_for_unknown_ids(ctx: AppContext) -> None:
    assert authz.team_of_corpus(ctx, "nope") is None
    assert authz.team_of_document(ctx, "nope") is None
    assert authz.team_of_pipeline(ctx, "nope") is None
    assert authz.team_of_dataset(ctx, "nope") is None
    assert authz.team_of_run(ctx, 999, "node") is None
    assert authz.team_of_run(ctx, "nope", "eval") is None
    assert authz.team_of_chunk(ctx, "nope") is None


def test_a_missing_id_and_an_unreachable_one_raise_the_same_error(ctx: AppContext) -> None:
    """A member of another team gets the very error a missing id gets."""
    a, other = create_team(ctx.db, "A")["id"], create_team(ctx.db, "Other")["id"]
    ids = _seed_chain(ctx, a, "a")
    user = seed_user(ctx, "outsider")
    add_member(ctx, other, user, "owner")
    principal = Principal(kind="session", scope="full", user_id=user, csrf_secret="s")
    wording = "Route specific wording."
    calls = {
        "corpus": authz.require_corpus,
        "document": authz.require_document,
        "pipeline": authz.require_pipeline,
        "dataset": authz.require_dataset,
        "chunk": authz.require_chunk,
    }
    for kind, require in calls.items():
        with pytest.raises(NotFound) as unreachable:
            require(ctx, principal, str(ids[kind]), message=wording)
        with pytest.raises(NotFound) as missing:
            require(ctx, principal, "nope", message=wording)
        assert unreachable.value.message == missing.value.message == wording
    with pytest.raises(NotFound) as unreachable_run:
        authz.require_run(ctx, principal, str(ids["eval_run"]), kind="eval", message=wording)
    with pytest.raises(NotFound) as missing_run:
        authz.require_run(ctx, principal, "nope", kind="eval", message=wording)
    assert unreachable_run.value.message == missing_run.value.message == wording


def test_require_defaults_to_the_resource_wording_and_returns_the_team(ctx: AppContext) -> None:
    a = create_team(ctx.db, "A")["id"]
    ids = _seed_chain(ctx, a, "a")
    principal = Principal(kind="session", scope="full", user_id="u", platform_admin=True, csrf_secret="s")
    assert authz.require_corpus(ctx, principal, str(ids["corpus"])) == a
    with pytest.raises(NotFound, match=r"Corpus nope was not found\."):
        authz.require_corpus(ctx, principal, "nope")
    with pytest.raises(NotFound, match=r"Node run 7 was not found\."):
        authz.require_run(ctx, principal, 7)


# ---- corpora per team ------------------------------------------------------------------------------


def test_two_teams_each_create_a_corpus_named_docs(client: TestClient, two_teams: dict[str, dict[str, Any]]) -> None:
    first = _corpus(client, "docs", "main")
    second = _corpus(client, "docs", "b")
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert first.json()["team_id"] == two_teams["main"]["id"]
    assert second.json()["team_id"] == two_teams["b"]["id"]


def test_the_same_team_cannot_reuse_a_name_and_the_error_names_nothing_else(
    client: TestClient, two_teams: dict[str, dict[str, Any]]
) -> None:
    other = _corpus(client, "docs", "b").json()
    assert _corpus(client, "docs", "main").status_code == 201
    dup = _corpus(client, "docs", "main")
    assert dup.status_code == 409
    assert dup.json()["error"]["message"] == "A corpus named 'docs' already exists."
    assert "details" not in dup.json()["error"]
    assert other["id"] not in dup.text and "Team B" not in dup.text


def test_renaming_into_a_taken_name_conflicts_only_within_the_team(
    client: TestClient, two_teams: dict[str, dict[str, Any]]
) -> None:
    _corpus(client, "taken", "b")
    mine = _corpus(client, "mine", "main").json()
    assert client.patch(f"/v1/corpora/{mine['id']}", json={"name": "taken"}).status_code == 200


def test_list_is_limited_to_the_selected_team(client: TestClient, two_teams: dict[str, dict[str, Any]]) -> None:
    _corpus(client, "one", "main")
    _corpus(client, "two", "b")

    def names(team: str) -> list[str]:
        return [c["name"] for c in client.get("/v1/corpora", headers={HEADER: team}).json()["items"]]

    assert names("main") == ["one"]
    assert names("b") == ["two"]
    assert names(two_teams["b"]["id"]) == ["two"]


def test_resource_routes_need_no_team_header(client: TestClient, two_teams: dict[str, dict[str, Any]]) -> None:
    corpus = _corpus(client, "docs", "b").json()
    assert client.get(f"/v1/corpora/{corpus['id']}").json()["team_id"] == two_teams["b"]["id"]


# ---- team selection --------------------------------------------------------------------------------


def test_header_may_be_left_out_while_exactly_one_team_exists(client: TestClient) -> None:
    created = _corpus(client, "docs")
    assert created.status_code == 201
    assert [c["id"] for c in client.get("/v1/corpora").json()["items"]] == [created.json()["id"]]


def test_header_is_required_once_several_teams_exist(client: TestClient, two_teams: dict[str, dict[str, Any]]) -> None:
    for resp in (client.get("/v1/corpora"), _corpus(client, "docs")):
        assert resp.status_code == 400
        error = resp.json()["error"]
        assert error["code"] == "team_required"
        assert {t["slug"] for t in error["details"]["teams"]} == {"main", "b"}
        assert set(error["details"]["teams"][0]) == {"id", "slug", "name"}
    assert client.get("/v1/corpora", headers={HEADER: "  "}).status_code == 400


def test_header_takes_a_team_id_or_a_slug_and_unknown_teams_are_404(
    client: TestClient, two_teams: dict[str, dict[str, Any]]
) -> None:
    assert _corpus(client, "by-slug", "b").status_code == 201
    assert _corpus(client, "by-id", two_teams["b"]["id"]).status_code == 201
    for resp in (client.get("/v1/corpora", headers={HEADER: "ghost"}), _corpus(client, "x", "ghost")):
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "not_found"


def test_before_the_first_team_a_list_is_empty_and_a_create_asks_for_a_team(settings: Settings) -> None:
    empty = open_context(settings)
    try:
        with TestClient(create_app(empty)) as c:
            assert c.get("/v1/corpora").json() == {"items": [], "next_cursor": None}
            error = c.post("/v1/corpora", json={"name": "docs"}).json()["error"]
    finally:
        empty.close()
    assert error["code"] == "team_required"
    assert error["details"] == {"teams": []}


def test_a_body_team_must_agree_with_the_header(client: TestClient, two_teams: dict[str, dict[str, Any]]) -> None:
    clash = client.post("/v1/corpora", json={"name": "docs", "team_id": two_teams["b"]["id"]}, headers={HEADER: "main"})
    assert clash.status_code == 400
    assert clash.json()["error"]["code"] == "team_conflict"
    agree = client.post("/v1/corpora", json={"name": "docs", "team_id": two_teams["b"]["id"]}, headers={HEADER: "b"})
    assert agree.status_code == 201
    assert agree.json()["team_id"] == two_teams["b"]["id"]


# ---- /teams ----------------------------------------------------------------------------------------


def test_create_list_and_read_teams(client: TestClient) -> None:
    created = _team(client, "Support Team")
    assert created["slug"] == "support-team"
    assert created["status"] == "active"
    assert created["external_group"] is None and created["external_allow_owner"] is False
    assert client.get(f"/v1/teams/{created['id']}").json() == created
    assert [t["slug"] for t in client.get("/v1/teams").json()["items"]] == ["main", "support-team"]
    assert client.get("/v1/teams/nope").status_code == 404


def test_team_slugs_are_unique_and_validated(client: TestClient) -> None:
    _team(client, "Alpha", "alpha")
    assert client.post("/v1/teams", json={"name": "Other", "slug": "alpha"}).status_code == 409
    assert client.post("/v1/teams", json={"name": "Other", "slug": "Not Valid"}).status_code == 422
    assert client.post("/v1/teams", json={"name": "   "}).status_code == 422
    assert client.post("/v1/teams", json={"name": "!!!"}).status_code == 422
    assert client.post("/v1/teams", json={"name": "7 Seas"}).json()["slug"] == "team-7-seas"


def test_patch_changes_only_the_fields_sent(client: TestClient) -> None:
    team = _team(client, "Alpha", "alpha")
    patched = client.patch(
        f"/v1/teams/{team['id']}",
        json={"name": "Alpha Two", "external_group": "idp-alpha", "external_default_role": "editor"},
    )
    assert patched.status_code == 200
    body = patched.json()
    assert (body["name"], body["slug"], body["status"]) == ("Alpha Two", "alpha", "active")
    assert (body["external_group"], body["external_default_role"]) == ("idp-alpha", "editor")

    renamed = client.patch(f"/v1/teams/{team['id']}", json={"slug": "alpha2", "status": "archived"}).json()
    assert (renamed["slug"], renamed["status"], renamed["external_group"]) == ("alpha2", "archived", "idp-alpha")
    cleared = client.patch(f"/v1/teams/{team['id']}", json={"external_group": None, "external_default_role": None})
    assert cleared.json()["external_group"] is None and cleared.json()["external_default_role"] is None


def test_a_platform_admin_can_allow_an_idp_group_to_grant_owner(client: TestClient) -> None:
    team = _team(client, "Alpha", "alpha")
    url = f"/v1/teams/{team['id']}"
    assert client.patch(url, json={"external_allow_owner": True}).json()["external_allow_owner"] is True
    assert client.patch(url, json={"name": "Alpha Two"}).json()["external_allow_owner"] is True
    assert client.patch(url, json={"external_allow_owner": False}).json()["external_allow_owner"] is False


def test_patch_rejects_bad_values_and_unknown_teams(client: TestClient) -> None:
    team = _team(client, "Alpha", "alpha")
    other = _team(client, "Beta", "beta")
    url = f"/v1/teams/{team['id']}"
    assert client.patch(url, json={"slug": other["slug"]}).status_code == 409
    assert client.patch(url, json={"status": "deleted"}).status_code == 422
    assert client.patch(url, json={"external_default_role": "root"}).status_code == 422
    assert client.patch(url, json={"name": None}).status_code == 422
    assert client.patch(url, json={"external_allow_owner": "maybe"}).status_code == 422
    assert client.patch("/v1/teams/nope", json={"name": "x"}).status_code == 404
    assert client.get(url).json()["slug"] == "alpha"


def test_keys_list_only_their_team_and_cannot_create_teams(client: TestClient) -> None:
    session = client.post(
        "/v1/auth/setup",
        json={"username": "alice", "password": PASSWORD, "team_name": "main"},
    ).json()
    headers = {"X-RAGCentre-CSRF": session["csrf"], HEADER: "main"}
    keys = {
        scope: client.post("/v1/keys", json={"name": scope, "scope": scope}, headers=headers).json()["key"]
        for scope in ("read", "full")
    }
    anonymous = TestClient(client.app)
    assert client.get("/v1/teams").status_code == 200  # the signed-in platform administrator
    for key in keys.values():
        auth = {"Authorization": f"Bearer {key}"}
        teams = anonymous.get("/v1/teams", headers=auth)
        assert teams.status_code == 200
        assert [t["slug"] for t in teams.json()["items"]] == ["main"]
        assert anonymous.post("/v1/teams", json={"name": "no"}, headers=auth).status_code == 403
    assert anonymous.get("/v1/teams").status_code == 401


# ---- first-run setup -------------------------------------------------------------------------------


def test_first_run_setup_creates_the_first_team(settings: Settings) -> None:
    fresh = open_context(settings)
    try:
        assert fresh.db.scalar("SELECT COUNT(*) FROM teams") == 0
        with TestClient(create_app(fresh)) as c:
            resp = c.post(
                "/v1/auth/setup",
                json={"username": "alice", "password": PASSWORD, "team_name": "Support Docs"},
            )
            assert resp.status_code == 201
            csrf = {"X-RAGCentre-CSRF": resp.json()["csrf"]}
            teams = c.get("/v1/teams").json()["items"]
            assert [(t["name"], t["slug"], t["status"]) for t in teams] == [("Support Docs", "support-docs", "active")]
            # Sessions always name the team, even when there is only one.
            assert (
                c.post("/v1/corpora", json={"name": "docs"}, headers={**csrf, HEADER: "support-docs"}).json()["team_id"]
                == teams[0]["id"]
            )
    finally:
        fresh.close()


def test_setup_needs_a_team_name_and_creates_nothing_without_one(settings: Settings) -> None:
    fresh = open_context(settings)
    try:
        with TestClient(create_app(fresh)) as c:
            assert c.post("/v1/auth/setup", json={"username": "alice", "password": PASSWORD}).status_code == 422
            bad = c.post("/v1/auth/setup", json={"username": "alice", "password": PASSWORD, "team_name": "!!"})
            assert bad.status_code == 422
        assert fresh.db.scalar("SELECT COUNT(*) FROM users") == 0
        assert fresh.db.scalar("SELECT COUNT(*) FROM teams") == 0
    finally:
        fresh.close()
