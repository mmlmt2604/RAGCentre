"""Provider names and destinations belong to the corpus's team, even for internal callers."""

from __future__ import annotations

import pytest

from ragcentre.context import AppContext
from ragcentre.errors import Conflict, ValidationFailed
from ragcentre.pipeline.planner import plan
from ragcentre.teams import create_team
from test_m5_pipelines import _base_pipeline, _corpus


def test_names_repeat_between_teams_without_ambiguous_resolution(ctx: AppContext) -> None:
    a = "team-main"
    b = create_team(ctx.db, "B", "b")["id"]
    left = ctx.providers.create("hash", "embedder", "builtin_hash", {}, team_id=a)
    right = ctx.providers.create("hash", "embedder", "builtin_hash", {}, team_id=b)
    assert left.id != right.id
    assert {p.id for p in ctx.providers.available(a)} == {left.id, ctx.providers.by_name("builtin-text").id}
    with pytest.raises(Conflict, match="ambiguous"):
        ctx.providers.by_name("hash")
    with pytest.raises(Conflict) as error:
        ctx.providers.create("hash", "embedder", "builtin_hash", {}, team_id=a)
    assert error.value.message == "A provider named 'hash' already exists."
    with pytest.raises(ValidationFailed, match="not available"):
        ctx.providers.for_team(a, right.id)


def test_shared_requires_explicit_enablement_and_revocation_takes_effect(ctx: AppContext) -> None:
    a = "team-main"
    b = create_team(ctx.db, "B", "b")["id"]
    shared = ctx.providers.create("embed", "embedder", "builtin_hash", {}, shared=True)
    assert shared.shared and shared.team_id is None
    assert shared.id not in {p.id for p in ctx.providers.available(a)}
    ctx.providers.grant(shared.id, a)
    assert ctx.providers.for_team(a, shared.id) == shared
    with pytest.raises(ValidationFailed):
        ctx.providers.for_team(b, shared.id)
    ctx.providers.revoke(shared.id, a)
    with pytest.raises(ValidationFailed):
        ctx.providers.for_team(a, shared.id)


def test_grants_and_creates_refuse_namespace_collisions(ctx: AppContext) -> None:
    own = ctx.providers.create("embed", "embedder", "builtin_hash", {})
    shared = ctx.providers.create("embed", "embedder", "builtin_hash", {}, shared=True)
    with pytest.raises(Conflict, match="'embed'"):
        ctx.providers.grant(shared.id, "team-main")
    ctx.providers.delete(own.id)
    ctx.providers.grant(shared.id, "team-main")
    with pytest.raises(Conflict, match="'embed'"):
        ctx.providers.create("embed", "embedder", "builtin_hash", {})
    with pytest.raises(Conflict, match="'builtin-text'"):
        ctx.providers.create("builtin-text", "embedder", "builtin_hash", {})


def test_planner_uses_corpus_team_for_shared_and_foreign_providers(ctx: AppContext) -> None:
    corpus = _corpus(ctx)
    foreign = create_team(ctx.db, "B", "b")["id"]
    ctx.providers.create("hash", "embedder", "builtin_hash", {}, team_id=foreign)
    store = ctx.providers.create("store", "vector_store", "sqlite_vec", {}, shared=True)
    raw = _base_pipeline()
    raw["nodes"][0]["routes"] = [{"mime": "*/*", "provider": "builtin-text"}]
    before = ctx.db.all("SELECT * FROM pipelines")
    result = plan(ctx, corpus, raw)
    assert not result["valid"]
    assert ctx.db.all("SELECT * FROM pipelines") == before
    ctx.providers.create("hash", "embedder", "builtin_hash", {}, team_id="team-main")
    assert not plan(ctx, corpus, raw)["valid"]
    ctx.providers.grant(store.id, "team-main")
    assert plan(ctx, corpus, raw)["valid"]
    ctx.providers.revoke(store.id, "team-main")
    assert not plan(ctx, corpus, raw)["valid"]


def test_team_store_paths_are_distinct_derived_and_cannot_be_reassigned(ctx: AppContext) -> None:
    a = ctx.providers.create("store", "vector_store", "sqlite_vec", {})
    bteam = create_team(ctx.db, "B", "b")["id"]
    b = ctx.providers.create("store", "vector_store", "sqlite_vec", {}, team_id=bteam)
    assert a.config["path"] == "team-main/store"
    assert b.config["path"] == f"{bteam}/store"
    with ctx.providers.lease(a.id) as left, ctx.providers.lease(b.id) as right:
        assert left.path != right.path
        assert left.path == ctx.settings.data_dir / "stores" / "team-main" / "store"
    for path in ("../escape", b.config["path"], "/tmp/escape"):
        with pytest.raises(ValidationFailed):
            ctx.providers.update(a.id, {"path": path})
    with pytest.raises(ValidationFailed):
        ctx.providers.create("override", "vector_store", "sqlite_vec", {"path": "custom"}, team_id="team-main")


def test_revocation_blocks_cached_calls_uploads_and_queries(ctx: AppContext, client) -> None:
    from ragcentre.pipeline.planner import create_pipeline

    shared = ctx.providers.create("hash", "embedder", "builtin_hash", {}, shared=True)
    ctx.providers.grant(shared.id, "team-main")
    ctx.providers.create("store", "vector_store", "sqlite_vec", {})
    corpus = _corpus(ctx)
    raw = _base_pipeline()
    raw["nodes"][0]["routes"] = [{"mime": "*/*", "provider": "builtin-text"}]
    pipeline = create_pipeline(ctx, corpus, raw)
    assert ctx.embeddings.embed("team-main", shared.id, "query", ["cached text"]).n_requests == 1
    ctx.providers.revoke(shared.id, "team-main")
    with pytest.raises(ValidationFailed):
        ctx.embeddings.embed("team-main", shared.id, "query", ["cached text"])
    before = [tuple(r) for r in ctx.db.all("SELECT * FROM documents")]
    upload = client.post(f"/v1/corpora/{corpus}/documents", files={"file": ("a.md", b"data", "text/markdown")})
    assert upload.status_code == 422
    assert [tuple(r) for r in ctx.db.all("SELECT * FROM documents")] == before
    query = client.post(f"/v1/corpora/{corpus}/query", json={"query": "x", "pipeline_id": pipeline})
    assert query.status_code == 422 and "hash" in query.json()["error"]["message"]
