"""Per-team accounting and daily token budgets on shared providers."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ragcentre import quotas
from ragcentre.context import AppContext, open_context
from ragcentre.enrichment import Request
from ragcentre.errors import ExecutionError, NotFound, ValidationFailed
from ragcentre.settings import Settings
from ragcentre.teams import create_team
from ragcentre.testing.fakes import LLM_URL, FakeServices

TEXTS = ["alpha beta gamma", "delta epsilon zeta eta", "theta iota kappa"]
REQUESTS = [
    Request(system=None, prompt=f"Summarize chunk {i} of the contract.", max_tokens=8, temperature=0.0)
    for i in range(3)
]


@dataclass
class World:
    ctx: AppContext
    fakes: FakeServices
    a: dict[str, str]
    b: dict[str, str]
    llm: str  # a shared LLM, enabled for both teams
    embedder: str  # a shared embedder, enabled for both teams


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    fakes = FakeServices()
    ctx = open_context(
        Settings(data_dir=tmp_path / "data", workers=0, discovery_urls="off"), http_client_factory=fakes.client_factory
    )
    a, b = create_team(ctx.db, "Alpha", "alpha"), create_team(ctx.db, "Beta", "beta")
    llm = ctx.providers.create(
        "shared-llm", "llm", "openai_compatible", {"base_url": LLM_URL, "model": "m"}, shared=True
    )
    embedder = ctx.providers.create("shared-hash", "embedder", "builtin_hash", {}, shared=True)
    for provider in (llm, embedder):
        for team in (a, b):
            ctx.providers.grant(provider.id, team["id"])
    yield World(ctx, fakes, a, b, llm.id, embedder.id)
    ctx.close()


def rows(ctx: AppContext, team_id: str) -> list[dict[str, object]]:
    return [dict(r) for r in ctx.db.all("SELECT * FROM team_usage WHERE team_id = ? ORDER BY provider_id", (team_id,))]


def test_every_llm_call_is_charged_to_the_team_that_made_it(world: World) -> None:
    w = world
    result = w.ctx.llm.complete_all(w.a["id"], w.llm, REQUESTS)
    [row] = rows(w.ctx, w.a["id"])
    assert row["provider_id"] == w.llm and row["calls"] == result.n_calls == 3
    assert row["tokens"] == result.tokens > 0
    assert rows(w.ctx, w.b["id"]) == []
    # A cached answer is not a call: nothing more is charged the second time.
    w.ctx.llm.complete_all(w.a["id"], w.llm, REQUESTS)
    assert rows(w.ctx, w.a["id"]) == [row]
    # The other team has its own cache and pays for its own calls, on its own row.
    w.ctx.llm.complete_all(w.b["id"], w.llm, REQUESTS)
    [row_b] = rows(w.ctx, w.b["id"])
    assert row_b["calls"] == 3 and rows(w.ctx, w.a["id"]) == [row]


def test_every_embedding_call_is_charged_per_batch_to_the_team(world: World) -> None:
    w = world
    result = w.ctx.embeddings.embed(w.a["id"], w.embedder, "document", TEXTS)
    [row] = rows(w.ctx, w.a["id"])
    assert row["provider_id"] == w.embedder and row["calls"] == result.n_requests >= 1
    assert isinstance(row["tokens"], int) and row["tokens"] >= sum(len(t) for t in TEXTS) // 4
    before = dict(row)
    w.ctx.embeddings.embed(w.a["id"], w.embedder, "document", TEXTS)  # all cached
    assert rows(w.ctx, w.a["id"]) == [before]
    w.ctx.embeddings.embed(w.b["id"], w.embedder, "document", TEXTS)  # no cross-team hit: B pays again
    assert len(rows(w.ctx, w.b["id"])) == 1 and rows(w.ctx, w.a["id"]) == [before]


def test_usage_accumulates_across_calls_on_one_day_row(world: World) -> None:
    w = world
    quotas.charge(w.ctx.db, w.a["id"], w.llm, 100)
    quotas.charge(w.ctx.db, w.a["id"], w.llm, 50, calls=2)
    assert quotas.used_today(w.ctx.db, w.a["id"], w.llm) == 150
    [row] = rows(w.ctx, w.a["id"])
    assert row["calls"] == 3 and row["day"] == quotas.today()


def test_an_overrun_stops_the_call_and_names_only_the_callers_team(world: World) -> None:
    w = world
    quotas.charge(w.ctx.db, w.b["id"], w.llm, 7777)  # another team's spend must never show up
    quotas.set_budget(w.ctx.db, w.a["id"], w.llm, 5000)
    quotas.charge(w.ctx.db, w.a["id"], w.llm, 4990)
    with pytest.raises(ExecutionError) as err:
        w.ctx.llm.complete_all(w.a["id"], w.llm, REQUESTS)
    exc = err.value
    assert exc.code == "llm_budget_exceeded" and not exc.retryable and exc.provider == "shared-llm"
    assert "alpha" in exc.message and "4990" in exc.message and "5000" in exc.message and "shared-llm" in exc.message
    for hidden in ("7777", "beta", "12767", "Beta"):
        assert hidden not in exc.message
    assert w.fakes.llm_requests == []  # stopped before the provider was called
    # The other team has no budget and is not held back by A's.
    assert w.ctx.llm.complete_all(w.b["id"], w.llm, REQUESTS).n_calls == 3


def test_an_embedding_overrun_uses_the_same_budget_error(world: World) -> None:
    w = world
    quotas.set_budget(w.ctx.db, w.a["id"], w.embedder, 3)
    quotas.charge(w.ctx.db, w.b["id"], w.embedder, 999)
    with pytest.raises(ExecutionError) as err:
        w.ctx.embeddings.embed(w.a["id"], w.embedder, "document", TEXTS)
    assert err.value.code == "llm_budget_exceeded" and "alpha" in err.value.message
    assert "999" not in err.value.message and "beta" not in err.value.message
    assert w.ctx.embeddings.embed(w.b["id"], w.embedder, "document", TEXTS).n_texts == 3
    assert rows(w.ctx, w.a["id"]) == []  # nothing was spent, so nothing was charged


def test_a_budget_is_per_day_and_lifting_it_lets_work_through(world: World) -> None:
    w = world
    quotas.set_budget(w.ctx.db, w.a["id"], w.embedder, 3)
    with pytest.raises(ExecutionError):
        w.ctx.embeddings.embed(w.a["id"], w.embedder, "document", TEXTS)
    # Yesterday's spend does not count today.
    w.ctx.db.execute(
        "INSERT INTO team_usage (team_id, provider_id, day, tokens, calls) VALUES (?, ?, '2001-01-01', 999999, 9)",
        (w.a["id"], w.embedder),
    )
    quotas.set_budget(w.ctx.db, w.a["id"], w.embedder, None)
    assert quotas.get_budget(w.ctx.db, w.a["id"], w.embedder) is None
    assert w.ctx.embeddings.embed(w.a["id"], w.embedder, "document", TEXTS).n_texts == 3


def test_the_provider_wide_budget_of_a_shared_provider_reveals_no_figures(world: World) -> None:
    w = world
    w.ctx.db.execute(
        "UPDATE providers SET config = ? WHERE id = ?",
        (json.dumps({"base_url": LLM_URL, "model": "m", "daily_token_budget": 100}), w.llm),
    )
    w.ctx.cache.execute("INSERT INTO llm_usage (provider_id, day, tokens) VALUES (?, ?, 4242)", (w.llm, quotas.today()))
    with pytest.raises(ExecutionError) as err:
        w.ctx.llm.complete_all(w.a["id"], w.llm, REQUESTS)
    assert err.value.code == "llm_budget_exceeded"
    assert "4242" not in err.value.message and "100" not in err.value.message
    assert "shared-llm" in err.value.message


def test_a_teams_own_provider_keeps_the_provider_budget_message(world: World) -> None:
    w = world
    own = w.ctx.providers.create(
        "own-llm",
        "llm",
        "openai_compatible",
        {"base_url": LLM_URL, "model": "m", "daily_token_budget": 100},
        team_id=w.a["id"],
    )
    w.ctx.cache.execute("INSERT INTO llm_usage (provider_id, day, tokens) VALUES (?, ?, 60)", (own.id, quotas.today()))
    with pytest.raises(ExecutionError) as err:
        w.ctx.llm.complete_all(w.a["id"], own.id, REQUESTS)
    assert "has used 60 of its 100 tokens" in err.value.message
    # Its calls are charged to the team too, whoever the provider belongs to.
    w.ctx.cache.execute("DELETE FROM llm_usage")
    w.ctx.llm.complete_all(w.a["id"], own.id, REQUESTS[:1])
    assert any(r["provider_id"] == own.id for r in rows(w.ctx, w.a["id"]))


def test_budgets_can_only_be_set_on_shared_providers_and_known_teams(world: World) -> None:
    w = world
    own = w.ctx.providers.create("own-hash", "embedder", "builtin_hash", {}, team_id=w.a["id"])
    with pytest.raises(ValidationFailed, match="not a shared provider"):
        quotas.set_budget(w.ctx.db, w.a["id"], own.id, 10)
    with pytest.raises(NotFound):
        quotas.set_budget(w.ctx.db, "no-such-team", w.llm, 10)
    with pytest.raises(NotFound):
        quotas.set_budget(w.ctx.db, w.a["id"], "no-such-provider", 10)
    with pytest.raises(ValidationFailed):
        quotas.set_budget(w.ctx.db, w.a["id"], w.llm, -1)
    with pytest.raises(ValidationFailed):
        quotas.set_ingest_concurrency(w.ctx.db, w.a["id"], -1)
    with pytest.raises(NotFound):
        quotas.set_ingest_concurrency(w.ctx.db, "no-such-team", 1)


def test_usage_lists_one_teams_spend_with_provider_names(world: World) -> None:
    w = world
    quotas.charge(w.ctx.db, w.a["id"], w.llm, 10)
    quotas.charge(w.ctx.db, w.b["id"], w.llm, 99)
    out = quotas.usage(w.ctx.db, w.a["id"])
    assert [(r["provider_name"], r["tokens"]) for r in out] == [("shared-llm", 10)]


def test_pipeline_runs_are_charged_to_the_corpus_team(ctx: AppContext, client: TestClient, fakes: FakeServices) -> None:
    from ragcentre.pipeline.planner import create_pipeline
    from test_enrichment import DOC, drain, enriched
    from test_m6_ingestion import _add_providers, _corpus, _upload

    _add_providers(ctx)
    llm = ctx.providers.create("llm", "llm", "openai_compatible", {"base_url": LLM_URL, "model": "m"})
    corpus_id = _corpus(ctx)
    _upload(client, corpus_id, DOC, external_id="manual")
    create_pipeline(ctx, corpus_id, enriched())
    assert drain(ctx) == []
    usage = {r["provider_id"]: r for r in rows(ctx, "team-main")}
    assert usage[llm.id]["calls"] == len(fakes.llm_requests) > 0
    embedder = ctx.providers.by_name("hash")
    assert embedder is not None and usage[embedder.id]["calls"] >= 1
    assert {r["team_id"] for r in ctx.db.all("SELECT team_id FROM team_usage")} == {"team-main"}
