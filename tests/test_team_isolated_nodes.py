"""Team-isolated nodes and caches (E6, review findings S01, S02, S04).

Two teams, two platform-owned embedders with the same model and settings but different endpoints and keys.
Whatever order the teams build in, a team's document text and queries reach only its own endpoint, a cached
answer is never served across teams, and a node run never reports a hit for bytes only the other team has
processed. Dedup inside one team keeps working.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragcentre.context import AppContext, open_context
from ragcentre.errors import NotFound
from ragcentre.hashing import MissingTeam, new_id, node_fp, parse_cache_key, team_fp
from ragcentre.pipeline.graph import resolve_pipeline
from ragcentre.pipeline.planner import create_pipeline, resolve_for_corpus
from ragcentre.retrieval.engine import query
from ragcentre.settings import Settings
from ragcentre.teams import corpus_team, create_team
from ragcentre.timeutil import now_iso
from team_capture_support import CaptureServices
from test_m6_ingestion import _pipeline, _upload
from test_m7_retrieval import drain

QUERY = "which clause covers the {m} warranty"


def doc(marker: str) -> bytes:
    return f"# Terms\n\nThe {marker} warranty clause covers every part for twenty four months.\n".encode()


@dataclass
class Side:
    slug: str
    team_id: str
    corpus_id: str
    host: str
    key: str
    pipeline_id: str = ""

    @property
    def marker(self) -> str:
        return f"zzz{self.slug}qqq"

    @property
    def question(self) -> str:
        return QUERY.format(m=self.marker)


@pytest.fixture
def fakes() -> CaptureServices:
    return CaptureServices()


@pytest.fixture
def sides(ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> dict[str, Side]:
    ctx.providers.create("store", "vector_store", "sqlite_vec", {})
    out: dict[str, Side] = {}
    for slug, host in (("a", "ea.test"), ("b", "eb.test")):
        team = create_team(ctx.db, slug.upper(), slug)
        corpus_id = new_id()
        ctx.db.execute(
            "INSERT INTO corpora (id, team_id, name, metadata_schema, created_at) VALUES (?, ?, ?, '{}', ?)",
            (corpus_id, team["id"], f"corpus-{slug}", now_iso()),
        )
        provider = ctx.providers.create(
            f"emb-{slug}", "embedder", "openai_compatible", {"base_url": f"http://{host}/v1", "model": "m"}
        )
        monkeypatch.setenv(f"RAGCENTRE_PROVIDER_CAP_KEY_{slug.upper()}", f"key-{slug}")
        ctx.providers.set_secret(provider.id, "api_key", env=f"RAGCENTRE_PROVIDER_CAP_KEY_{slug.upper()}")
        out[slug] = Side(slug, team["id"], corpus_id, host, f"key-{slug}")
    return out


def pipeline_for(side: Side) -> dict[str, Any]:
    cfg = _pipeline()
    cfg["nodes"][2]["provider"] = f"emb-{side.slug}"
    return cfg


def ingest(ctx: AppContext, client: TestClient, side: Side, content: bytes | None = None, name: str = "a.md") -> str:
    body = doc(side.marker) if content is None else content
    uploaded = _upload(client, side.corpus_id, body, filename=name)
    if not side.pipeline_id:
        side.pipeline_id = create_pipeline(ctx, side.corpus_id, pipeline_for(side))
    drain(ctx)
    return str(uploaded["id"])


def ask(ctx: AppContext, side: Side) -> dict[str, Any]:
    return query(ctx, side.corpus_id, side.pipeline_id, side.question)


def run_stats(ctx: AppContext, side: Side, node_type: str, document_id: str | None = None) -> list[dict[str, Any]]:
    rows = ctx.db.all(
        "SELECT r.stats FROM node_runs r JOIN nodes n ON n.fingerprint = r.node_fp "
        "WHERE r.corpus_id = ? AND n.type = ? AND (? IS NULL OR r.document_id = ?) ORDER BY r.id",
        (side.corpus_id, node_type, document_id, document_id),
    )
    return [json.loads(r["stats"]) for r in rows]


ORDERS = [("a", "b"), ("b", "a")]


# ---- 1. the probe: each team's text and queries reach only its own endpoint ----------------------------


@pytest.mark.parametrize(("first", "second"), ORDERS)
def test_text_and_queries_reach_only_the_owning_teams_endpoint(
    ctx: AppContext,
    client: TestClient,
    fakes: CaptureServices,
    sides: dict[str, Side],
    first: str,
    second: str,
) -> None:
    for slug in (first, second):
        ingest(ctx, client, sides[slug])
    for slug in (first, second):
        ask(ctx, sides[slug])

    for slug, other in (("a", "b"), ("b", "a")):
        side, foreign = sides[slug], sides[other]
        texts = fakes.texts(side.host)
        assert any(side.marker in t for t in texts), "the team's own endpoint never saw its text"
        assert any(side.question in t for t in texts), "the team's own endpoint never saw its query"
        assert not any(foreign.marker in t for t in texts), f"team {other}'s text or query reached {side.host}"
        assert {s.authorization for s in fakes.seen(side.host)} == {f"Bearer {side.key}"}


@pytest.mark.parametrize(("first", "second"), ORDERS)
def test_identical_configurations_do_not_share_nodes(
    ctx: AppContext, client: TestClient, sides: dict[str, Side], first: str, second: str
) -> None:
    for slug in (first, second):
        ingest(ctx, client, sides[slug])
    nodes: dict[str, dict[str, str]] = {}
    for slug, side in sides.items():
        rows = ctx.db.all(
            "SELECT n.type, n.fingerprint, n.resolved FROM pipeline_nodes pn JOIN nodes n ON n.fingerprint = pn.node_fp "
            "WHERE pn.pipeline_id = ?",
            (side.pipeline_id,),
        )
        nodes[slug] = {r["type"]: r["fingerprint"] for r in rows}
        embed = next(r for r in rows if r["type"] == "embed")
        provider = ctx.providers.get(json.loads(embed["resolved"])["runtime"]["provider_id"])
        assert provider.name == f"emb-{slug}"
    assert nodes["a"].keys() == nodes["b"].keys()
    assert all(nodes["a"][t] != nodes["b"][t] for t in nodes["a"])
    assert len({fp for n in nodes.values() for fp in n.values()}) == 2 * len(nodes["a"])


# ---- 4. dedup inside one team keeps working ----------------------------------------------------------------


def test_the_same_team_reingesting_the_same_bytes_hits_its_own_cache(
    ctx: AppContext, client: TestClient, fakes: CaptureServices, sides: dict[str, Side]
) -> None:
    side = sides["a"]
    ingest(ctx, client, side)
    asked = fakes.requests_to(side.host)
    assert asked >= 1
    second = ingest(ctx, client, side, name="copy.md", content=doc(side.marker))
    parse = run_stats(ctx, side, "parse", second)
    embed = run_stats(ctx, side, "embed", second)
    assert parse[0]["cache_hit"] is True
    assert embed[0]["n_cache_hits"] == embed[0]["n_texts"] > 0
    assert fakes.requests_to(side.host) == asked, "re-ingesting the same bytes made an outbound call"


# ---- 5. fingerprints ------------------------------------------------------------------------------------------


def test_node_fingerprints_differ_across_teams_and_are_stable_within_one() -> None:
    args = ("chunk", 1, {"x": 1}, ["up"])
    assert node_fp("team-a", *args) == node_fp("team-a", *args)
    assert node_fp("team-a", *args) != node_fp("team-b", *args)
    key = ("parser-fp", {"o": 1}, "c" * 64)
    assert parse_cache_key("team-a", *key) == parse_cache_key("team-a", *key)
    assert parse_cache_key("team-a", *key) != parse_cache_key("team-b", *key)
    # One namespace per kind: a node and a parse key never collide.
    assert team_fp("team-a", "node", {"k": 1}) != team_fp("team-a", "parse", {"k": 1})


@pytest.mark.parametrize("missing", [None, "", 0, b"team"])
def test_a_missing_team_is_an_error_not_a_shared_namespace(missing: Any) -> None:
    with pytest.raises(MissingTeam):
        node_fp(missing, "chunk", 1, {}, [])
    with pytest.raises(MissingTeam):
        parse_cache_key(missing, "p", {}, "c" * 64)
    with pytest.raises(MissingTeam):
        resolve_pipeline({"name": "p", "nodes": []}, lambda name: None, team_id=missing)


def test_a_corpus_without_a_team_row_is_not_found(ctx: AppContext) -> None:
    with pytest.raises(NotFound):
        corpus_team(ctx.db, new_id())
    with pytest.raises(NotFound):
        resolve_for_corpus(ctx, new_id(), {"name": "p", "nodes": []})


def test_fingerprints_are_stable_across_restarts(
    ctx: AppContext, client: TestClient, sides: dict[str, Side], fakes: CaptureServices, settings: Settings
) -> None:
    side = sides["a"]
    ingest(ctx, client, side)
    stored = {
        r["fingerprint"]
        for r in ctx.db.all("SELECT n.fingerprint FROM nodes n JOIN pipeline_nodes pn ON pn.node_fp = n.fingerprint")
    }
    ctx.close()
    reopened = open_context(settings, http_client_factory=fakes.client_factory)
    try:
        again = resolve_for_corpus(reopened, side.corpus_id, {**pipeline_for(side), "name": "again"})
        assert again.valid
        assert {n.node_fp for n in again.nodes} == stored
    finally:
        reopened.close()
