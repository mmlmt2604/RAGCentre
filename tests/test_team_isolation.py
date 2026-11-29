"""Team isolation: a caller reaches only their own teams' data, and acts within the role they hold there.

The expectations below are written out here, route by route, from the rules the product promises. They
are not read from the route policy table or from ``authz``, so a wrong table entry or a missed check
fails a test instead of agreeing with itself.

Rules:
- A resource in another team, or one that does not exist, is a 404 that differs only in the echoed id.
- A viewer reads, queries and downloads; an editor also writes; an owner also manages keys.
- Owners manage team providers; only platform administrators publish shared providers.
- Platform routes (teams, maintenance, OCR discovery) are for platform administrators.
- A key is tied to one team and never manages providers or keys.
- A denied call changes no row in any table.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragcentre.api.app import create_app
from ragcentre.api.policy import ROUTES, Policy
from ragcentre.context import open_context
from ragcentre.pipeline.planner import create_pipeline
from ragcentre.settings import Settings
from ragcentre.testing.fakes import FakeServices
from teams_support import (
    World,
    add_member,
    audit_rows,
    build_world,
    last_audit_id,
    login,
    remove_member,
    seed_user,
    set_role,
    set_team_status,
    snapshot,
)
from test_auth_route_matrix_release import READ, SESSION_ONLY
from test_m6_ingestion import _add_providers, _pipeline
from test_m7_retrieval import drain

_counter = itertools.count(1)


def uniq(prefix: str = "n") -> str:
    return f"{prefix}{next(_counter)}"


# ---- the world and one team's resources ----------------------------------------------------------


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    fakes = FakeServices()
    ctx = open_context(
        # The cap on denied rows would hide rows from the checks below; it has its own tests.
        Settings(
            data_dir=tmp_path_factory.mktemp("isolation"),
            workers=0,
            discovery_urls="off",
            audit_denied_per_minute=1_000_000,
        ),
        http_client_factory=fakes.client_factory,
    )
    _add_providers(ctx)
    try:
        with TestClient(create_app(ctx)) as client:
            yield build_world(ctx, client)
    finally:
        ctx.close()


@dataclass
class Scene:
    """Everything one team owns that a route can name."""

    team: str
    ids: dict[str, Any]

    def fill(self, template: str) -> str:
        ids = dict(self.ids, key="api_key")
        if template.startswith("/v1/eval/runs/"):
            ids["run_id"] = self.ids["eval_run_id"]
        return template.format(**ids)


ITEMS = [{"question": "How long is the warranty?", "targets": [{"document": "manual", "text_contains": "twenty four"}]}]
MANUAL = b"# Warranty\n\nWarranty lasts twenty four months.\n\n## Claims\n\nWarranty claims require a receipt."


def make_scene(w: World, slug: str, *, run: bool = True) -> Scene:
    """A corpus with a document, two built pipelines, a dataset, an evaluation run, a node run and a key,
    all made over the API by the team's owner."""
    owner = f"{slug}_owner"
    tag = uniq(slug)
    created = w.call(owner, "POST", "/v1/corpora", team=slug, json={"name": f"corpus-{tag}"})
    assert created.status_code == 201, created.text
    corpus = created.json()["id"]
    up = w.call(
        owner,
        "POST",
        f"/v1/corpora/{corpus}/documents",
        files={"file": ("manual.md", MANUAL, "text/markdown")},
        data={"external_id": "manual"},
    )
    assert up.status_code == 201, up.text
    pipelines = []
    for name in ("one", "two"):
        config = _pipeline()
        config["name"] = f"{name}-{tag}"
        pipelines.append(create_pipeline(w.ctx, corpus, config))
    drain(w.ctx)
    ds = w.call(
        owner,
        "POST",
        f"/v1/corpora/{corpus}/eval/datasets",
        data={"name": f"qa-{tag}"},
        files={"file": ("qa.jsonl", "\n".join(json.dumps(i) for i in ITEMS).encode(), "application/jsonl")},
    )
    assert ds.status_code == 201, ds.text
    eval_run = None
    if run:  # a dataset with a run cannot be deleted, so a scene for a delete is made without one
        started = w.call(
            owner,
            "POST",
            "/v1/eval/runs",
            json={"dataset_id": ds.json()["id"], "pipeline_ids": pipelines, "k_values": [1, 3]},
        )
        assert started.status_code == 201, started.text
        eval_run = started.json()["id"]
    node_run = w.ctx.db.scalar("SELECT id FROM node_runs WHERE corpus_id = ? ORDER BY id LIMIT 1", (corpus,))
    chunk = w.ctx.db.scalar(
        "SELECT k.id FROM chunks k JOIN documents d ON d.id = k.document_id WHERE d.corpus_id = ? LIMIT 1", (corpus,)
    )
    key = w.ctx.accounts.create_key(
        f"k-{tag}", "read", team_id=w.teams[slug]["id"], created_by_user_id=w.users[f"{slug}_owner"]
    )
    provider = w.ctx.providers.create(uniq("managed"), "embedder", "builtin_hash", {}, team_id=w.teams[slug]["id"]).id
    assert node_run is not None and chunk is not None
    return Scene(
        slug,
        {
            "corpus_id": corpus,
            "document_id": up.json()["id"],
            "pipeline_id": pipelines[0],
            "other_pipeline_id": pipelines[1],
            "dataset_id": ds.json()["id"],
            "eval_run_id": eval_run,
            "run_id": node_run,
            "chunk_id": chunk,
            "key_id": key["id"],
            "provider_id": provider,
            "team_id": w.teams[slug]["id"],
            # The team's owner: who the members routes and the user routes name.
            "username": f"{slug}_owner",
            "user_id": w.users[f"{slug}_owner"],
        },
    )


@pytest.fixture(scope="module")
def scenes(world: World) -> dict[str, Scene]:
    return {slug: make_scene(world, slug) for slug in ("a", "b")}


# ---- the routes: what each one needs, and a valid request for it ----------------------------------

VIEWER, EDITOR, OWNER, ADMIN = 1, 2, 3, 4
ROLE_RANK = {"a_viewer": VIEWER, "a_and_b": VIEWER, "a_editor": EDITOR, "a_owner": OWNER, "admin": ADMIN}


@dataclass(frozen=True)
class Case:
    method: str
    template: str
    needs: int  # the lowest role that may call it
    build: Callable[[Scene], dict[str, Any]]  # request arguments, after the path
    kind: str = "resource"  # resource | collection | provider | platform
    ok: tuple[int, ...] = (200, 201, 202, 204)

    @property
    def writes(self) -> bool:
        return self.method not in {"GET", "HEAD"} and not (self.template.endswith("/query") and self.method == "POST")

    @property
    def id(self) -> str:
        return f"{self.method} {self.template}"


def _none(_: Scene) -> dict[str, Any]:
    return {}


def _pipeline_body(_: Scene) -> dict[str, Any]:
    config = _pipeline()
    config["name"] = uniq("p")
    return {"json": config}


def _upload(_: Scene) -> dict[str, Any]:
    return {"files": {"file": (f"{uniq('f')}.md", b"# New\n\nSomething new to read.", "text/markdown")}}


def _dataset(_: Scene) -> dict[str, Any]:
    body = "\n".join(json.dumps(i) for i in ITEMS).encode()
    return {"data": {"name": uniq("qa")}, "files": {"file": ("qa.jsonl", body, "application/jsonl")}}


CASES: tuple[Case, ...] = (
    # reading and querying: viewer
    Case("GET", "/v1/corpora/{corpus_id}", VIEWER, _none),
    Case("GET", "/v1/corpora/{corpus_id}/documents", VIEWER, _none),
    Case("GET", "/v1/corpora/{corpus_id}/pipelines", VIEWER, _none),
    Case("GET", "/v1/documents/{document_id}", VIEWER, _none),
    Case(
        "GET", "/v1/documents/{document_id}/chunks", VIEWER, lambda s: {"params": {"pipeline_id": s.ids["pipeline_id"]}}
    ),
    Case("GET", "/v1/documents/{document_id}/content", VIEWER, _none),
    Case(
        "GET", "/v1/documents/{document_id}/parsed", VIEWER, lambda s: {"params": {"pipeline_id": s.ids["pipeline_id"]}}
    ),
    Case(
        "GET",
        "/v1/documents/{document_id}/outline",
        VIEWER,
        lambda s: {"params": {"pipeline_id": s.ids["pipeline_id"]}},
    ),
    Case("GET", "/v1/chunks/{chunk_id}", VIEWER, _none),
    Case("GET", "/v1/pipelines/{pipeline_id}/status", VIEWER, _none),
    Case(
        "POST",
        "/v1/corpora/{corpus_id}/query",
        VIEWER,
        lambda s: {"json": {"query": "warranty", "pipeline_id": s.ids["pipeline_id"]}},
    ),
    Case("GET", "/v1/pipelines/{pipeline_id}", VIEWER, _none),
    Case(
        "GET", "/v1/pipelines/{pipeline_id}/diff", VIEWER, lambda s: {"params": {"against": s.ids["other_pipeline_id"]}}
    ),
    Case("GET", "/v1/node-runs", VIEWER, lambda s: {"params": {"corpus_id": s.ids["corpus_id"]}}),
    Case("GET", "/v1/corpora/{corpus_id}/eval/datasets", VIEWER, _none),
    Case("GET", "/v1/eval/datasets/{dataset_id}", VIEWER, _none),
    Case("GET", "/v1/eval/datasets/{dataset_id}/items", VIEWER, _none),
    Case("GET", "/v1/corpora/{corpus_id}/eval/runs", VIEWER, _none),
    Case("GET", "/v1/eval/runs/{run_id}", VIEWER, _none),
    Case(
        "GET",
        "/v1/eval/runs/{run_id}/items",
        VIEWER,
        lambda s: {"params": {"a": s.ids["pipeline_id"], "b": s.ids["other_pipeline_id"], "metric": "recall@3"}},
    ),
    # the team's own audit log: owner
    Case("GET", "/v1/teams/{team_id}/audit", OWNER, _none),
    Case("GET", "/v1/teams/{team_id}/query-counts", OWNER, _none),
    # the team's own usage, limits and budgets: owner. Setting a limit or a budget is for platform administrators.
    Case("GET", "/v1/teams/{team_id}/usage", OWNER, _none),
    # the team's members: owner. The one name used is the team's sole owner, so a role that leaves them an
    # owner changes nothing and removing them is refused as the last owner.
    Case("GET", "/v1/teams/{team_id}/members", OWNER, _none),
    Case("GET", "/v1/teams/{team_id}/member-candidates", OWNER, lambda s: {"params": {"q": "viewer"}}),
    Case("PUT", "/v1/teams/{team_id}/members/{username}", OWNER, lambda s: {"json": {"role": "owner"}}),
    Case("DELETE", "/v1/teams/{team_id}/members/{username}", OWNER, _none, ok=(409,)),
    # writing: editor
    Case("PATCH", "/v1/corpora/{corpus_id}", EDITOR, lambda s: {"json": {"name": uniq("renamed")}}),
    Case("PATCH", "/v1/corpora/{corpus_id}/metadata-schema", EDITOR, lambda s: {"json": {"fields": {}}}),
    Case(
        "PUT",
        "/v1/corpora/{corpus_id}/active-pipeline",
        EDITOR,
        lambda s: {"json": {"pipeline_id": s.ids["pipeline_id"]}},
    ),
    Case("POST", "/v1/corpora/{corpus_id}/pipelines", EDITOR, _pipeline_body),
    Case("POST", "/v1/pipelines/{pipeline_id}/retry-failed", EDITOR, _none),
    Case("POST", "/v1/pipelines/{pipeline_id}/archive", EDITOR, _none),
    Case("POST", "/v1/corpora/{corpus_id}/documents", EDITOR, _upload),
    Case("PATCH", "/v1/documents/{document_id}", EDITOR, lambda s: {"json": {"attributes": {"x": 1}}}),
    Case("DELETE", "/v1/documents/{document_id}", EDITOR, _none),
    Case("PUT", "/v1/documents/{document_id}/content", EDITOR, _upload),
    Case("POST", "/v1/node-runs/{run_id}/retry", EDITOR, _none),
    Case("POST", "/v1/corpora/{corpus_id}/eval/datasets", EDITOR, _dataset),
    Case("DELETE", "/v1/eval/datasets/{dataset_id}", EDITOR, _none),
    Case(
        "POST",
        "/v1/eval/runs",
        EDITOR,
        lambda s: {
            "json": {"dataset_id": s.ids["dataset_id"], "pipeline_ids": [s.ids["pipeline_id"]], "k_values": [1]}
        },
    ),
    # the team's collections: the caller names the team in the header
    Case("GET", "/v1/corpora", VIEWER, _none, kind="collection"),
    Case("POST", "/v1/corpora", EDITOR, lambda s: {"json": {"name": uniq("corpus")}}, kind="collection"),
    Case("GET", "/v1/keys", VIEWER, _none, kind="collection"),
    Case("POST", "/v1/keys", VIEWER, lambda s: {"json": {"name": uniq("key"), "scope": "read"}}, kind="collection"),
    Case("DELETE", "/v1/keys/{key_id}", OWNER, _none),
    # team providers
    Case("GET", "/v1/providers", VIEWER, _none, kind="collection"),
    Case(
        "POST",
        "/v1/providers",
        OWNER,
        lambda s: {"json": {"name": uniq("hash"), "kind": "embedder", "type": "builtin_hash", "config": {}}},
        kind="collection",
    ),
    Case("GET", "/v1/providers/{provider_id}", VIEWER, _none),
    Case("PATCH", "/v1/providers/{provider_id}", OWNER, lambda s: {"json": {"config": {}}}),
    Case("DELETE", "/v1/providers/{provider_id}", OWNER, _none, ok=(204, 409)),
    Case("POST", "/v1/providers/{provider_id}/test", OWNER, _none),
    Case("POST", "/v1/providers/{provider_id}/ocr-check", ADMIN, _none, kind="platform", ok=(200, 409, 422)),
    Case(
        "PUT",
        "/v1/providers/{provider_id}/secrets/{key}",
        OWNER,
        lambda s: {"json": {"env": "X"}},
        ok=(200, 422),
    ),
    Case("DELETE", "/v1/providers/{provider_id}/secrets/{key}", OWNER, _none, ok=(200, 422)),
    # the platform
    Case("GET", "/v1/shared-providers", ADMIN, _none, kind="platform"),
    Case(
        "POST",
        "/v1/shared-providers",
        ADMIN,
        lambda s: {"json": {"name": uniq("published"), "kind": "embedder", "type": "builtin_hash"}},
        kind="platform",
    ),
    Case("PUT", "/v1/providers/{provider_id}/teams/{team_id}", ADMIN, _none, kind="platform", ok=(422,)),
    Case("DELETE", "/v1/providers/{provider_id}/teams/{team_id}", ADMIN, _none, kind="platform", ok=(422,)),
    Case("GET", "/v1/teams/{team_id}/limits", ADMIN, _none, kind="platform"),
    Case("PUT", "/v1/teams/{team_id}/limits", ADMIN, lambda s: {"json": {"ingest_concurrency": None}}, kind="platform"),
    Case("GET", "/v1/teams/{team_id}/provider-budgets/{provider_id}", ADMIN, _none, kind="platform"),
    Case(
        "PUT",
        "/v1/teams/{team_id}/provider-budgets/{provider_id}",
        ADMIN,
        lambda s: {"json": {"daily_token_budget": 1000}},
        kind="platform",
        ok=(200, 422),  # the scene's provider belongs to the team, and only a shared provider takes a budget
    ),
    Case("POST", "/v1/admin/gc", ADMIN, _none, kind="platform"),
    Case("POST", "/v1/admin/cache/clear", ADMIN, lambda s: {"json": {"transforms": True}}, kind="platform"),
    Case("GET", "/v1/teams", VIEWER, _none, kind="team-list"),
    Case("POST", "/v1/teams", ADMIN, lambda s: {"json": {"name": uniq("T")}}, kind="platform"),
    Case("GET", "/v1/teams/{team_id}", ADMIN, _none, kind="platform"),
    Case("PATCH", "/v1/teams/{team_id}", ADMIN, lambda s: {"json": {"name": uniq("Renamed")}}, kind="platform"),
    Case("GET", "/v1/audit", ADMIN, _none, kind="platform"),
    Case("GET", "/v1/users", ADMIN, _none, kind="platform"),
    Case("POST", "/v1/users", ADMIN, lambda s: {"json": {"username": uniq("newbie")}}, kind="platform"),
    Case("GET", "/v1/users/{user_id}", ADMIN, _none, kind="platform"),
    Case("PATCH", "/v1/users/{user_id}", ADMIN, lambda s: {"json": {"display_name": "Renamed"}}, kind="platform"),
    Case("GET", "/v1/users/{user_id}/keys", ADMIN, _none, kind="platform"),
    Case("POST", "/v1/users/{user_id}/setup-link", ADMIN, _none, kind="platform"),
    Case("GET", "/v1/ocr-services", ADMIN, _none, kind="platform"),
    Case("POST", "/v1/ocr-services/scan", ADMIN, _none, kind="platform"),
)

# Routes any signed-in caller may use, whatever their teams.
ANY_AUTHENTICATED = {
    ("POST", "/v1/auth/logout"),
    ("POST", "/v1/auth/password"),
    ("GET", "/v1/auth/me"),
    ("GET", "/v1/auth/csrf"),
    ("GET", "/v1/provider-types"),
    *((m, p) for m in ("GET", "HEAD") for p in ("/v1/docs", "/v1/docs/oauth2-redirect", "/v1/openapi.json")),
}


def test_every_api_route_has_an_isolation_case() -> None:
    """A new route must be added to this table (and so be judged) or this fails."""
    api = {(r.method, r.template) for r in ROUTES if r.template.startswith("/v1/") and r.policy is not Policy.PUBLIC}
    listed = {(c.method, c.template) for c in CASES}
    assert listed | ANY_AUTHENTICATED == api
    assert not listed & ANY_AUTHENTICATED


# ---- who may do what ------------------------------------------------------------------------------

PRINCIPALS = (
    "a_owner",
    "a_editor",
    "a_viewer",
    "a_and_b",
    "b_owner",
    "nobody",
    "admin",
    "key_a_read",
    "key_a_full",
    "key_b_read",
    "key_b_full",
    "key_unknown",
    "anonymous",
)


def expect(who: str, case: Case) -> tuple[int | None, str | None]:
    """The status (``None`` for success) and error code a principal should get from ``case`` on team A.

    ``a_and_b`` is a viewer in A and an owner in B; ``admin`` is a platform administrator with no
    membership; ``nobody`` has an account and no team.
    """
    if who in {"anonymous", "key_unknown"}:
        return 401, "unauthorized"
    if case.kind == "team-list":
        return None, None
    if who.startswith("key_"):
        return _expect_key(who, case)
    if case.kind == "platform":
        return (None, None) if who == "admin" else (403, "forbidden")
    if case.kind == "provider":
        return (None, None) if who == "admin" else (403, "forbidden")
    rank = ROLE_RANK.get(who, 0)
    if rank == 0:  # in no team that holds the resource
        return 404, "not_found"
    return (None, None) if rank >= case.needs else (403, "forbidden")


def _expect_key(who: str, case: Case) -> tuple[int | None, str | None]:
    scope = who.rsplit("_", 1)[1]
    own = who.startswith("key_a")
    if scope == "read" and (case.method, case.template) not in READ:
        return 403, "forbidden"
    if (case.method, case.template) in SESSION_ONLY:
        return 403, "forbidden"  # keys never manage keys
    if case.template.startswith("/v1/providers") or case.kind in {"platform", "provider"} or case.needs > EDITOR:
        return 403, "forbidden"
    if not own:
        return (400, "team_conflict") if case.kind == "collection" else (404, "not_found")
    return (None, None) if case.needs <= EDITOR else (403, "forbidden")


def request_for(w: World, who: str, case: Case, scene: Scene) -> Any:
    """Send ``case`` as ``who``, naming team A in the header where the route is a collection."""
    path = scene.fill(case.template)
    team = scene.team if case.kind in {"collection", "provider"} else None
    if case.template.startswith("/v1/teams/"):
        path = case.template.format(
            team_id=scene.ids["team_id"], username=scene.ids["username"], provider_id=scene.ids["provider_id"]
        )
    return w.call(who, case.method, path, team=team, **case.build(scene))


# Providers are not team data yet: a team owner may read the built-in one, so only the callers below
# are judged for them, and team owners are left to the provider-ownership work.
PROVIDER_JUDGED = {"admin", "a_editor", "a_viewer", "key_a_read", "key_a_full", "anonymous", "key_unknown"}


def _params() -> list[Any]:
    return [
        pytest.param(c, who, id=f"{c.id}|{who}")
        for c in CASES
        for who in PRINCIPALS
        if c.kind != "provider" or who in PROVIDER_JUDGED
    ]


@pytest.mark.parametrize(("case", "who"), _params())
def test_every_route_for_every_principal(world: World, scenes: dict[str, Scene], case: Case, who: str) -> None:
    status, code = expect(who, case)
    if status is None:
        # A call that works may change things, so it gets resources of its own.
        scene = make_scene(world, "a", run=False) if case.writes else scenes["a"]
        response = request_for(world, who, case, scene)
        assert response.status_code in case.ok, (case.id, who, response.status_code, response.text[:300])
        return
    scene = scenes["a"]
    before, audit_before = snapshot(world.ctx), last_audit_id(world.ctx)
    response = request_for(world, who, case, scene)
    assert response.status_code == status, (case.id, who, response.status_code, response.text[:300])
    assert response.json()["error"]["code"] == code, (case.id, who, response.text[:300])
    assert snapshot(world.ctx) == before, "a denied call must not change any row outside the audit tables"
    # The audit tables gain exactly one `denied` row for an authenticated caller that authorization refused,
    # and nothing for a caller with no credential or a refusal that is not a denial (a key on a session route).
    recorded = audit_rows(world.ctx, audit_before)
    if status in {400, 403, 404}:
        assert len(recorded) == 1, (case.id, who, recorded)
        row = recorded[0]
        assert (row["action"], row["outcome"], row["target_type"]) == ("denied", code, "route"), row
        assert row["actor_kind"] == ("key" if who.startswith("key_") else "session"), row
        assert row["team_id"] in {None, world.teams["a"]["id"]}, row
    else:
        assert recorded == [], (case.id, who, recorded)
    assert world.ctx.db.scalar("SELECT COUNT(*) FROM team_query_counts WHERE count < 1") == 0


def test_viewer_is_told_what_they_are_and_who_can(world: World, scenes: dict[str, Scene]) -> None:
    upload = world.call(
        "a_viewer",
        "POST",
        f"/v1/corpora/{scenes['a'].ids['corpus_id']}/documents",
        files={"file": ("x.md", b"# x", "text/markdown")},
    )
    assert upload.status_code == 403
    assert upload.json()["error"] == {
        "code": "forbidden",
        "message": "You are a viewer in team a. Editors and owners can upload documents.",
    }
    for case in (c for c in CASES if c.kind == "resource" and c.needs == EDITOR):
        r = request_for(world, "a_viewer", case, scenes["a"])
        assert r.status_code == 403
        assert r.json()["error"]["message"].startswith("You are a viewer in team a. Editors and owners can "), case.id


# ---- a foreign resource looks exactly like a missing one -------------------------------------------


def _missing_scene(real: Scene) -> Scene:
    """The same ids, none of which exist."""
    ids = {k: (999_999_001 if k == "run_id" else f"missing-{k}") for k in real.ids}
    return Scene(real.team, ids)


def _anonymise(text: str, scene: Scene) -> str:
    for value in sorted((str(v) for v in scene.ids.values()), key=len, reverse=True):
        text = text.replace(value, "<id>")
    return text


RESOURCE_CASES = [c for c in CASES if c.kind == "resource"]


@pytest.mark.parametrize("case", RESOURCE_CASES, ids=lambda c: c.id)
def test_a_foreign_id_and_a_missing_one_get_the_same_404(world: World, scenes: dict[str, Scene], case: Case) -> None:
    real = scenes["a"]
    missing = _missing_scene(real)
    foreign = request_for(world, "b_owner", case, real)
    absent = request_for(world, "b_owner", case, missing)
    assert foreign.status_code == absent.status_code == 404, (case.id, foreign.text, absent.text)
    assert _anonymise(foreign.text, real) == _anonymise(absent.text, missing)
    assert dict(foreign.headers).keys() >= {"cache-control"}
    assert foreign.headers["cache-control"] == absent.headers["cache-control"]


@pytest.mark.parametrize("case", [c for c in RESOURCE_CASES if c.needs == EDITOR], ids=lambda c: c.id)
def test_a_viewer_cannot_tell_a_real_resource_from_a_missing_one_by_writing(
    world: World, scenes: dict[str, Scene], case: Case
) -> None:
    """A member is told they lack the role only for something they can already see; the missing id is a 404."""
    real = request_for(world, "a_viewer", case, scenes["a"])
    absent = request_for(world, "a_viewer", case, _missing_scene(scenes["a"]))
    assert (real.status_code, absent.status_code) == (403, 404)


# ---- ids a request names besides the one in its path ---------------------------------------------


def test_second_ids_must_be_in_the_same_team(world: World, scenes: dict[str, Scene]) -> None:
    a, b = scenes["a"].ids, scenes["b"].ids
    # An editor in both teams: nothing but the team of each id stops them.
    both = _member(world, "a", "editor")
    add_member(world.ctx, world.teams["b"]["id"], world.users[both], "editor")
    world.creds["both"] = world.creds[both]
    before = snapshot(world.ctx)
    # (who, method, path, kwargs): each names one team's resource and another's in a second id.
    attempts = [
        ("b_owner", "GET", f"/v1/pipelines/{b['pipeline_id']}/diff", {"params": {"against": a["pipeline_id"]}}),
        ("both", "GET", f"/v1/pipelines/{b['pipeline_id']}/diff", {"params": {"against": a["pipeline_id"]}}),
        ("both", "GET", f"/v1/pipelines/{a['pipeline_id']}/diff", {"params": {"against": b["pipeline_id"]}}),
        ("b_owner", "GET", f"/v1/corpora/{b['corpus_id']}/documents", {"params": {"pipeline_id": a["pipeline_id"]}}),
        ("both", "GET", f"/v1/corpora/{b['corpus_id']}/documents", {"params": {"pipeline_id": a["pipeline_id"]}}),
        ("both", "GET", f"/v1/documents/{b['document_id']}/chunks", {"params": {"pipeline_id": a["pipeline_id"]}}),
        ("both", "GET", f"/v1/documents/{b['document_id']}/parsed", {"params": {"pipeline_id": a["pipeline_id"]}}),
        ("both", "GET", f"/v1/documents/{b['document_id']}/outline", {"params": {"pipeline_id": a["pipeline_id"]}}),
        (
            "both",
            "POST",
            f"/v1/corpora/{b['corpus_id']}/query",
            {"json": {"query": "x", "pipeline_id": a["pipeline_id"]}},
        ),
        (
            "both",
            "PUT",
            f"/v1/corpora/{b['corpus_id']}/active-pipeline",
            {"json": {"pipeline_id": a["pipeline_id"]}},
        ),
        (
            "both",
            "POST",
            "/v1/eval/runs",
            {"json": {"dataset_id": b["dataset_id"], "pipeline_ids": [a["pipeline_id"]], "k_values": [1]}},
        ),
        (
            "both",
            "POST",
            "/v1/eval/runs",
            {"json": {"dataset_id": a["dataset_id"], "pipeline_ids": [b["pipeline_id"]], "k_values": [1]}},
        ),
        (
            "both",
            "GET",
            f"/v1/eval/runs/{b['eval_run_id']}/items",
            {"params": {"a": a["pipeline_id"], "b": b["pipeline_id"], "metric": "recall@3"}},
        ),
        ("both", "GET", "/v1/node-runs", {"params": {"corpus_id": b["corpus_id"], "pipeline_id": a["pipeline_id"]}}),
        ("both", "GET", "/v1/node-runs", {"params": {"document_id": b["document_id"], "corpus_id": a["corpus_id"]}}),
    ]
    for who, method, path, kwargs in attempts:
        response = world.call(who, method, path, **kwargs)
        assert response.status_code == 404, (who, method, path, response.status_code, response.text[:200])
    assert snapshot(world.ctx) == before


def test_a_pipeline_cannot_name_a_provider_another_team_owns(world: World, scenes: dict[str, Scene]) -> None:
    world.ctx.providers.create(
        "b-only-hash", "embedder", "builtin_hash", {"dimensions": 64}, team_id=world.teams["b"]["id"]
    )
    world.ctx.db.execute("UPDATE providers SET team_id = ? WHERE name = 'b-only-hash'", (world.teams["b"]["id"],))
    config = _pipeline()
    config["name"] = uniq("uses-b")
    config["nodes"][2]["provider"] = "b-only-hash"
    before = snapshot(world.ctx)
    foreign = world.call("a_owner", "POST", f"/v1/corpora/{scenes['a'].ids['corpus_id']}/pipelines", json=config)
    assert foreign.status_code == 422, foreign.text
    config["nodes"][2]["provider"] = "no-such-provider"
    missing = world.call("a_owner", "POST", f"/v1/corpora/{scenes['a'].ids['corpus_id']}/pipelines", json=config)
    assert missing.status_code == 422
    assert foreign.text.replace("b-only-hash", "<x>") == missing.text.replace("no-such-provider", "<x>")
    assert snapshot(world.ctx) == before
    config["nodes"][2]["provider"] = "b-only-hash"
    own = world.call("b_owner", "POST", f"/v1/corpora/{scenes['b'].ids['corpus_id']}/pipelines", json=config)
    assert own.status_code == 201, own.text


def _corpora_with_runs(world: World, team: str) -> set[str]:
    rows = world.ctx.db.all(
        "SELECT DISTINCT r.corpus_id FROM node_runs r JOIN corpora c ON c.id = r.corpus_id WHERE c.team_id = ?",
        (world.teams[team]["id"],),
    )
    return {row["corpus_id"] for row in rows}


def test_listings_show_only_the_callers_team(world: World, scenes: dict[str, Scene]) -> None:
    a, b = scenes["a"].ids, scenes["b"].ids
    in_a, in_b = _corpora_with_runs(world, "a"), _corpora_with_runs(world, "b")
    assert a["corpus_id"] in in_a and b["corpus_id"] in in_b and not in_a & in_b

    def all_runs(who: str) -> set[str]:
        corpora: set[str] = set()
        cursor = None
        while True:
            params = {"limit": 500, **({"cursor": cursor} if cursor else {})}
            page = world.call(who, "GET", "/v1/node-runs", params=params).json()
            corpora.update(r["corpus_id"] for r in page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                return corpora

    runs = {who: all_runs(who) for who in ("a_owner", "b_owner", "a_viewer", "key_a_full", "admin")}
    assert runs["a_owner"] == runs["a_viewer"] == runs["key_a_full"] == in_a
    assert runs["b_owner"] == in_b
    assert runs["admin"] == in_a | in_b
    assert world.call("nobody", "GET", "/v1/node-runs").json()["items"] == []
    for who, team in (("a_owner", "a"), ("b_owner", "b"), ("a_and_b", "a"), ("a_and_b", "b")):
        listed = {
            c["id"] for c in world.call(who, "GET", "/v1/corpora", team=team, params={"limit": 500}).json()["items"]
        }
        mine = {
            r["id"] for r in world.ctx.db.all("SELECT id FROM corpora WHERE team_id = ?", (world.teams[team]["id"],))
        }
        assert listed == mine, (who, team)


def test_a_denied_retry_leaves_the_run_alone(world: World, scenes: dict[str, Scene]) -> None:
    run = scenes["a"].ids["run_id"]
    world.ctx.db.execute("UPDATE node_runs SET status = 'failed', attempt = 3, error_code = 'x' WHERE id = ?", (run,))
    before = snapshot(world.ctx)
    for who, status in (("b_owner", 404), ("a_viewer", 403), ("key_b_full", 404), ("key_a_read", 403)):
        assert world.call(who, "POST", f"/v1/node-runs/{run}/retry").status_code == status, who
    for who, status in (("b_owner", 404), ("a_viewer", 403)):
        assert (
            world.call(who, "POST", f"/v1/pipelines/{scenes['a'].ids['pipeline_id']}/retry-failed").status_code
            == status
        )
    assert snapshot(world.ctx) == before
    row = world.ctx.db.one("SELECT status, attempt FROM node_runs WHERE id = ?", (run,))
    assert (row["status"], row["attempt"]) == ("failed", 3)
    world.ctx.db.execute(
        "UPDATE node_runs SET status = 'succeeded', attempt = 1, error_code = NULL WHERE id = ?", (run,)
    )


# ---- the team header -------------------------------------------------------------------------------


def test_a_session_must_name_a_team_for_collections(world: World) -> None:
    for who, teams in (("a_owner", {"a"}), ("a_and_b", {"a", "b"}), ("admin", {"a", "b"})):
        r = world.call(who, "GET", "/v1/corpora")
        assert r.status_code == 400 and r.json()["error"]["code"] == "team_required", who
        listed = {t["slug"] for t in r.json()["error"]["details"]["teams"]}
        assert listed >= teams
        if who != "admin":
            assert listed == teams  # only the caller's own teams
    r = world.call("nobody", "GET", "/v1/corpora")
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"


def test_a_team_the_caller_is_not_in_looks_like_one_that_does_not_exist(world: World) -> None:
    foreign = world.call("a_owner", "GET", "/v1/corpora", team="b")
    absent = world.call("a_owner", "GET", "/v1/corpora", team="nowhere")
    assert foreign.status_code == absent.status_code == 404
    assert foreign.text.replace("'b'", "'x'") == absent.text.replace("'nowhere'", "'x'")
    by_id = world.call("a_owner", "GET", "/v1/corpora", team=world.teams["b"]["id"])
    assert by_id.status_code == 404
    assert world.call("a_owner", "GET", "/v1/corpora", team=world.teams["a"]["id"]).status_code == 200


def test_a_key_is_pinned_to_its_team(world: World) -> None:
    ok = world.call("key_a_full", "GET", "/v1/corpora")
    assert ok.status_code == 200
    assert world.call("key_a_full", "GET", "/v1/corpora", team="a").status_code == 200
    foreign = world.call("key_a_full", "GET", "/v1/corpora", team="b")
    absent = world.call("key_a_full", "GET", "/v1/corpora", team="nowhere")
    assert foreign.status_code == absent.status_code == 400
    assert foreign.json()["error"]["code"] == absent.json()["error"]["code"] == "team_conflict"
    assert foreign.json()["error"]["message"] == absent.json()["error"]["message"]


def test_an_unknown_key_is_denied_everywhere(world: World, scenes: dict[str, Scene]) -> None:
    ids = scenes["a"].ids
    for method, path in (
        ("GET", "/v1/corpora"),
        ("GET", f"/v1/corpora/{ids['corpus_id']}"),
        ("GET", f"/v1/documents/{ids['document_id']}/content"),
        ("POST", f"/v1/corpora/{ids['corpus_id']}/query"),
        ("GET", "/v1/auth/whoami"),
    ):
        r = world.call("key_unknown", method, path, json={"query": "x"} if method == "POST" else None)
        assert r.status_code == 401, (path, r.status_code)
        assert r.json()["error"]["message"] == "This key is unknown or was revoked."


def test_keys_created_over_the_api_belong_to_the_header_team(world: World) -> None:
    made = world.call("a_owner", "POST", "/v1/keys", team="a", json={"name": uniq("k"), "scope": "full"})
    assert made.status_code == 201
    row = world.ctx.db.one("SELECT team_id, created_by_user_id FROM api_keys WHERE id = ?", (made.json()["id"],))
    assert row["team_id"] == world.teams["a"]["id"] and row["created_by_user_id"] == world.users["a_owner"]
    secret = made.json()["key"]
    who = world.client.get("/v1/auth/whoami", headers={"Authorization": f"Bearer {secret}"}).json()
    assert who == {
        "scope": "full",
        "kind": "key",
        "key_id": made.json()["id"],
        "key_name": made.json()["name"],
        "expires_at": made.json()["expires_at"],
        "role_cap": "owner",
        "effective_scope": "full",
        "team_slug": "a",
        "team_id": world.teams["a"]["id"],
        "team_name": world.ctx.db.scalar("SELECT name FROM teams WHERE id = ?", (world.teams["a"]["id"],)),
    }
    # B cannot see or revoke it.
    assert made.json()["id"] not in {
        k["id"] for k in world.call("b_owner", "GET", "/v1/keys", team="b").json()["items"]
    }
    assert world.call("b_owner", "DELETE", f"/v1/keys/{made.json()['id']}").status_code == 404
    # A key made for A cannot act in B, even though its creator belongs to B.
    both = world.call("a_and_b", "POST", "/v1/keys", team="b", json={"name": uniq("k"), "scope": "full"})
    assert both.status_code == 201
    assert (
        world.call("a_and_b", "POST", "/v1/keys", team="a", json={"name": uniq("k"), "scope": "full"}).status_code
        == 403
    )


# ---- roles change on the next call ------------------------------------------------------------------


def _member(world: World, team: str, role: str) -> str:
    name = uniq("user")
    user_id = seed_user(world.ctx, name)
    add_member(world.ctx, world.teams[team]["id"], user_id, role)
    world.creds[name] = login(world.ctx, user_id, name)
    world.users[name] = user_id
    return name


def test_a_removed_member_loses_access_on_the_next_call(world: World, scenes: dict[str, Scene]) -> None:
    name = _member(world, "a", "editor")
    path = f"/v1/corpora/{scenes['a'].ids['corpus_id']}"
    assert world.call(name, "GET", path).status_code == 200
    remove_member(world.ctx, world.teams["a"]["id"], world.users[name])
    gone = world.call(name, "GET", path)
    assert gone.status_code == 404
    assert world.call(name, "GET", "/v1/corpora", team="a").status_code == 404
    assert world.call(name, "GET", "/v1/auth/me").json()["memberships"] == []


def test_a_demotion_applies_on_the_next_call(world: World, scenes: dict[str, Scene]) -> None:
    name = _member(world, "a", "owner")
    corpus = scenes["a"].ids["corpus_id"]
    assert world.call(name, "POST", "/v1/keys", team="a", json={"name": uniq("k"), "scope": "read"}).status_code == 201
    set_role(world.ctx, world.teams["a"]["id"], world.users[name], "editor")
    assert world.call(name, "POST", "/v1/keys", team="a", json={"name": uniq("k"), "scope": "read"}).status_code == 201
    assert world.call(name, "PATCH", f"/v1/corpora/{corpus}", json={"name": uniq("r")}).status_code == 200
    set_role(world.ctx, world.teams["a"]["id"], world.users[name], "viewer")
    denied = world.call(name, "PATCH", f"/v1/corpora/{corpus}", json={"name": uniq("r")})
    assert denied.status_code == 403
    assert world.call(name, "GET", f"/v1/corpora/{corpus}").status_code == 200
    set_role(world.ctx, world.teams["a"]["id"], world.users[name], "editor")
    assert world.call(name, "PATCH", f"/v1/corpora/{corpus}", json={"name": uniq("r")}).status_code == 200


def test_the_highest_role_across_sources_applies(world: World, scenes: dict[str, Scene]) -> None:
    name = _member(world, "a", "viewer")
    add_member(world.ctx, world.teams["a"]["id"], world.users[name], "editor", source="idp")
    corpus = scenes["a"].ids["corpus_id"]
    assert world.call(name, "PATCH", f"/v1/corpora/{corpus}", json={"name": uniq("r")}).status_code == 200
    me = world.call(name, "GET", "/v1/auth/me").json()["memberships"]
    assert [m["role"] for m in me] == ["editor"]


def test_an_archived_team_is_closed_to_its_members_and_open_to_administrators(
    world: World, scenes: dict[str, Scene]
) -> None:
    other = world.ctx.db  # a third team keeps the shared A and B untouched
    from ragcentre.teams import create_team

    team = create_team(other, "C", "c")
    name = _member(world, "a", "owner")
    add_member(world.ctx, team["id"], world.users[name], "owner")
    corpus = world.call(name, "POST", "/v1/corpora", team="c", json={"name": uniq("c")})
    assert corpus.status_code == 201
    path = f"/v1/corpora/{corpus.json()['id']}"
    set_team_status(world.ctx, team["id"], "archived")
    for method, p, kwargs in (
        ("GET", path, {}),
        ("PATCH", path, {"json": {"name": uniq("r")}}),
        ("GET", "/v1/corpora", {"team": "c"}),
    ):
        r = world.call(name, method, p, **kwargs)
        assert r.status_code == 403 and r.json()["error"]["code"] == "team_archived", (method, p, r.text)
    assert world.call("admin", "GET", "/v1/teams").status_code == 200
    assert world.call("admin", "PATCH", f"/v1/teams/{team['id']}", json={"status": "active"}).status_code == 200
    assert world.call(name, "GET", path).status_code == 200


# ---- one person, different roles --------------------------------------------------------------------


def test_a_person_in_two_teams_has_a_role_in_each_and_deep_links_need_no_header(
    world: World, scenes: dict[str, Scene]
) -> None:
    a, b = scenes["a"].ids, scenes["b"].ids
    me = world.call("a_and_b", "GET", "/v1/auth/me").json()
    assert {m["team_slug"]: m["role"] for m in me["memberships"]} == {"a": "viewer", "b": "owner"}
    assert all(set(m) == {"team_id", "team_slug", "team_name", "role"} for m in me["memberships"])
    # Deep links to either team work with no header, at that team's role.
    assert world.call("a_and_b", "GET", f"/v1/documents/{a['document_id']}").status_code == 200
    assert world.call("a_and_b", "GET", f"/v1/documents/{b['document_id']}").status_code == 200
    assert world.call("a_and_b", "PATCH", f"/v1/corpora/{a['corpus_id']}", json={"name": uniq("r")}).status_code == 403
    assert world.call("a_and_b", "PATCH", f"/v1/corpora/{b['corpus_id']}", json={"name": uniq("r")}).status_code == 200
    # A header that names another team does not change which team a resource belongs to.
    assert world.call("a_and_b", "GET", f"/v1/corpora/{a['corpus_id']}", team="b").status_code == 200


def test_me_for_an_administrator_and_for_nobody(world: World) -> None:
    admin = world.call("admin", "GET", "/v1/auth/me").json()
    assert admin["memberships"] == [] and admin["is_platform_admin"] is True
    nobody = world.call("nobody", "GET", "/v1/auth/me").json()
    assert nobody["memberships"] == [] and nobody["is_platform_admin"] is False


# ---- what a viewer can do, and the headers on every answer ---------------------------------------------


def test_a_viewer_can_query_and_download_but_not_upload(world: World, scenes: dict[str, Scene]) -> None:
    ids = scenes["a"].ids
    hits = world.call(
        "a_viewer",
        "POST",
        f"/v1/corpora/{ids['corpus_id']}/query",
        json={"query": "warranty", "pipeline_id": ids["pipeline_id"]},
    )
    assert hits.status_code == 200 and hits.json()["results"], hits.text
    original = world.call("a_viewer", "GET", f"/v1/documents/{ids['document_id']}/content")
    assert original.status_code == 200 and original.content == MANUAL
    assert original.headers["content-type"].startswith("text/markdown")
    assert original.headers["x-content-type-options"] == "nosniff"
    upload = world.call(
        "a_viewer",
        "POST",
        f"/v1/corpora/{ids['corpus_id']}/documents",
        files={"file": ("x.md", b"# x", "text/markdown")},
    )
    assert upload.status_code == 403


def test_every_authenticated_answer_is_uncacheable_and_varies_by_team(world: World, scenes: dict[str, Scene]) -> None:
    ids = scenes["a"].ids
    answers = [
        world.call("a_viewer", "GET", f"/v1/corpora/{ids['corpus_id']}"),  # success
        world.call("a_viewer", "GET", f"/v1/documents/{ids['document_id']}/content"),  # a download
        world.call("b_owner", "GET", f"/v1/corpora/{ids['corpus_id']}"),  # 404
        world.call("a_viewer", "PATCH", f"/v1/corpora/{ids['corpus_id']}", json={"name": "x"}),  # 403
        world.call("a_owner", "GET", "/v1/corpora"),  # 400 team_required
        world.call("key_a_read", "GET", f"/v1/corpora/{ids['corpus_id']}"),
        world.call("anonymous", "GET", "/v1/corpora"),  # 401
    ]
    for r in answers:
        assert "no-store" in r.headers["cache-control"], r.url
        assert "x-ragcentre-team-id" in r.headers["vary"].lower(), r.url


# ---- cost ---------------------------------------------------------------------------------------------


def test_a_request_reads_memberships_once(
    world: World, scenes: dict[str, Scene], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard reads the caller's memberships while resolving the principal; the handler reuses them."""
    import ragcentre.api.authz as authz_module
    import ragcentre.api.principal as principal_module

    calls: list[str] = []
    real = principal_module.memberships_of

    def counting(db: Any, user_id: str) -> Any:
        calls.append(user_id)
        return real(db, user_id)

    monkeypatch.setattr(principal_module, "memberships_of", counting)
    monkeypatch.setattr(authz_module, "memberships_of", counting)
    ids = scenes["a"].ids
    for method, path, kwargs in (
        ("GET", f"/v1/corpora/{ids['corpus_id']}", {}),
        ("GET", f"/v1/documents/{ids['document_id']}/content", {}),
        (
            "POST",
            f"/v1/corpora/{ids['corpus_id']}/query",
            {"json": {"query": "warranty", "pipeline_id": ids["pipeline_id"]}},
        ),
        ("GET", "/v1/node-runs", {}),
        ("GET", "/v1/corpora", {"team": "a"}),
    ):
        calls.clear()
        assert world.call("a_and_b", method, path, **kwargs).status_code == 200, path
        assert len(calls) == 1, (path, calls)
