"""Team-isolated nodes and caches (E6, review findings S01, S02, S04).

Two teams, two platform-owned embedders with the same model and settings but different endpoints and keys.
Whatever order the teams build in, a team's document text and queries reach only its own endpoint, a cached
answer is never served across teams, and a node run never reports a hit for bytes only the other team has
processed. Dedup inside one team keeps working.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragcentre.context import AppContext, open_context
from ragcentre.db.connection import Database
from ragcentre.db.migrate import migrate_cache, split_statements
from ragcentre.errors import NotFound
from ragcentre.hashing import MissingTeam, new_id, node_fp, parse_cache_key, team_fp
from ragcentre.pipeline.graph import resolve_pipeline
from ragcentre.pipeline.planner import create_pipeline, resolve_for_corpus
from ragcentre.queue.tasks import run_task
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
    with_llm: bool = False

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
    store = ctx.providers.create("store", "vector_store", "sqlite_vec", {}, shared=True)
    out: dict[str, Side] = {}
    for slug, host in (("a", "ea.test"), ("b", "eb.test")):
        team = create_team(ctx.db, slug.upper(), slug)
        ctx.providers.grant(store.id, team["id"])
        ctx.providers.create(
            f"llm-{slug}",
            "llm",
            "openai_compatible",
            {"base_url": f"http://l{slug}.test/v1", "model": "c"},
            team_id=team["id"],
        )
        corpus_id = new_id()
        ctx.db.execute(
            "INSERT INTO corpora (id, team_id, name, metadata_schema, created_at) VALUES (?, ?, ?, '{}', ?)",
            (corpus_id, team["id"], f"corpus-{slug}", now_iso()),
        )
        provider = ctx.providers.create(
            f"emb-{slug}",
            "embedder",
            "openai_compatible",
            {"base_url": f"http://{host}/v1", "model": "m"},
            team_id=team["id"],
        )
        monkeypatch.setenv(f"RAGCENTRE_PROVIDER_CAP_KEY_{slug.upper()}", f"key-{slug}")
        ctx.providers.set_secret(provider.id, "api_key", env=f"RAGCENTRE_PROVIDER_CAP_KEY_{slug.upper()}")
        out[slug] = Side(slug, team["id"], corpus_id, host, f"key-{slug}")
    return out


def pipeline_for(side: Side) -> dict[str, Any]:
    cfg = _pipeline()
    cfg["nodes"][2]["provider"] = f"emb-{side.slug}"
    if side.with_llm:
        cfg["nodes"].insert(
            2, {"id": "enrich", "type": "enrich", "inputs": ["chunk"], "provider": f"llm-{side.slug}", "options": {}}
        )
        embed = next(n for n in cfg["nodes"] if n["id"] == "embed")
        embed["inputs"] = ["enrich"]
        cfg["retrieval"]["transform"] = {"mode": "multi_query", "provider": f"llm-{side.slug}"}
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


# ---- 2 and 3. no cached answer or hit crosses teams --------------------------------------------------


@pytest.mark.parametrize(("first", "second"), ORDERS)
def test_the_same_bytes_in_two_teams_never_hit_the_other_teams_cache(
    ctx: AppContext,
    client: TestClient,
    fakes: CaptureServices,
    sides: dict[str, Side],
    first: str,
    second: str,
) -> None:
    shared = b"# Shared\n\nThe very same bytes uploaded by two different teams about one clause.\n"
    ids = {slug: ingest(ctx, client, sides[slug], shared) for slug in (first, second)}
    for slug in (first, second):
        side = sides[slug]
        parse = run_stats(ctx, side, "parse", ids[slug])
        embed = run_stats(ctx, side, "embed", ids[slug])
        assert [s["cache_hit"] for s in parse] == [False], (
            f"team {slug} saw a parse hit for bytes only the other team parsed"
        )
        assert [s["n_cache_hits"] for s in embed] == [0]
        assert embed[0]["n_texts"] > 0
        # The team's own endpoint was asked for every text.
        assert fakes.requests_to(side.host) >= 1


@pytest.mark.parametrize(("first", "second"), ORDERS)
def test_a_cached_query_vector_is_not_served_to_the_other_team(
    ctx: AppContext,
    client: TestClient,
    fakes: CaptureServices,
    sides: dict[str, Side],
    first: str,
    second: str,
) -> None:
    for slug in (first, second):
        ingest(ctx, client, sides[slug], doc("common"))
    question = "which clause covers the common warranty"
    query(ctx, sides[first].corpus_id, sides[first].pipeline_id, question)
    assert any(question in t for t in fakes.texts(sides[first].host))
    before = fakes.requests_to(sides[second].host)
    query(ctx, sides[second].corpus_id, sides[second].pipeline_id, question)
    assert fakes.requests_to(sides[second].host) == before + 1
    assert question in fakes.seen(sides[second].host)[-1].texts[0]
    # The vector the second team searched with came from its own endpoint.
    cached = ctx.cache.all("SELECT * FROM embeddings WHERE role = 'query'")
    assert len(cached) == 2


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


@pytest.mark.parametrize(("first", "second"), ORDERS)
def test_enrichment_answers_and_transforms_are_not_shared_across_teams(
    ctx: AppContext,
    client: TestClient,
    fakes: CaptureServices,
    sides: dict[str, Side],
    first: str,
    second: str,
) -> None:
    shared = b"# Shared\n\nThe very same clause text, uploaded by two teams to their own language models.\n"
    question = "what does the shared clause say"
    for side in sides.values():
        side.with_llm = True
    ids = {slug: ingest(ctx, client, sides[slug], shared) for slug in (first, second)}
    for slug in (first, second):
        side = sides[slug]
        enrich = run_stats(ctx, side, "enrich", ids[slug])
        assert [s["n_cache_hits"] for s in enrich] == [0], f"team {slug} was answered from the other team's cache"
        assert fakes.requests_to(f"l{slug}.test") >= 1
    asked = {slug: fakes.requests_to(f"l{slug}.test") for slug in (first, second)}
    results = {
        slug: query(ctx, sides[slug].corpus_id, sides[slug].pipeline_id, question, debug=True)
        for slug in (first, second)
    }
    for slug in (first, second):
        assert results[slug]["transform"]["cached"] is False
        assert fakes.requests_to(f"l{slug}.test") == asked[slug] + 1, "the query transform skipped its own team's model"
        assert any(question in t for t in fakes.texts(f"l{slug}.test"))
    teams = {r["team_id"] for r in ctx.cache.all("SELECT team_id FROM query_transforms")}
    assert teams == {sides["a"].team_id, sides["b"].team_id}
    llm_teams = {r["team_id"] for r in ctx.cache.all("SELECT team_id FROM llm_responses")}
    assert llm_teams == {sides["a"].team_id, sides["b"].team_id}
    # Each team's own repeat is still answered from its own cache.
    again = query(ctx, sides[first].corpus_id, sides[first].pipeline_id, question, debug=True)
    assert again["transform"]["cached"] is True
    assert fakes.requests_to(f"l{first}.test") == asked[first] + 1


@pytest.mark.parametrize(("first", "second"), ORDERS)
def test_deleting_a_document_removes_only_its_own_teams_parsed_copy(
    ctx: AppContext, client: TestClient, sides: dict[str, Side], first: str, second: str
) -> None:
    shared = b"# Shared\n\nThe very same bytes uploaded by two different teams about one clause.\n"
    ids = {slug: ingest(ctx, client, sides[slug], shared) for slug in (first, second)}
    assert ctx.db.scalar("SELECT COUNT(DISTINCT team_id) FROM parse_cache") == 2
    assert client.delete(f"/v1/documents/{ids[first]}").status_code == 202
    run_task(ctx, {"kind": "delete_document", "payload": json.dumps({"document_id": ids[first]})})
    left = ctx.db.all("SELECT team_id FROM parse_cache")
    assert {r["team_id"] for r in left} == {sides[second].team_id}
    # The other team's document still reads and answers queries: the shared raw blob was kept for it.
    assert ctx.blobs.get(ctx.db.scalar("SELECT content_sha256 FROM documents WHERE id = ?", (ids[second],)))
    assert ask(ctx, sides[second])["results"]


# ---- 6. the cache file ---------------------------------------------------------------------------------------


OLD_CACHE_SCHEMA = """
CREATE TABLE embeddings (
  embedder_fp TEXT NOT NULL, role TEXT NOT NULL, text_sha256 TEXT NOT NULL,
  dim INTEGER NOT NULL, vector BLOB NOT NULL,
  PRIMARY KEY (embedder_fp, role, text_sha256)
) WITHOUT ROWID;
CREATE TABLE llm_responses (
  llm_fp TEXT NOT NULL, request_sha256 TEXT NOT NULL,
  text TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
  PRIMARY KEY (llm_fp, request_sha256)
) WITHOUT ROWID;
CREATE TABLE llm_usage (
  provider_id TEXT NOT NULL, day TEXT NOT NULL, tokens INTEGER NOT NULL,
  PRIMARY KEY (provider_id, day)
) WITHOUT ROWID;
CREATE TABLE query_transforms (
  transform_fp TEXT NOT NULL, query_sha256 TEXT NOT NULL,
  output TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY (transform_fp, query_sha256)
) WITHOUT ROWID;
"""
TEAM_CACHES = ("embeddings", "llm_responses", "query_transforms")


def _primary_key(db: Database, table: str) -> list[str]:
    rows = [r for r in db.all(f"PRAGMA table_info({table})") if r["pk"]]
    return [r["name"] for r in sorted(rows, key=lambda r: r["pk"])]


def test_a_fresh_cache_keys_every_content_table_by_team(ctx: AppContext) -> None:
    for table in TEAM_CACHES:
        assert _primary_key(ctx.cache, table)[0] == "team_id", table
    assert "team_id" not in {r["name"] for r in ctx.cache.all("PRAGMA table_info(llm_usage)")}


def test_a_cache_file_in_the_old_shape_is_recreated_and_keeps_spend_counts(tmp_path: Path) -> None:
    cache = Database(tmp_path / "cache.db")
    with cache.write() as conn:
        for stmt in split_statements(OLD_CACHE_SCHEMA):
            conn.execute(stmt)
        conn.execute("INSERT INTO embeddings VALUES ('fp', 'document', 'sha', 1, x'00000000')")
        conn.execute("INSERT INTO llm_responses VALUES ('fp', 'req', 'answer', 1, 1)")
        conn.execute("INSERT INTO query_transforms VALUES ('fp', 'q', '[]', 'now')")
        conn.execute("INSERT INTO llm_usage VALUES ('p', '2026-01-01', 7)")
    migrate_cache(cache)
    for table in TEAM_CACHES:
        assert _primary_key(cache, table)[0] == "team_id", table
        assert cache.scalar(f"SELECT COUNT(*) FROM {table}") == 0, (
            f"{table} kept entries nobody can attribute to a team"
        )
    assert cache.scalar("SELECT tokens FROM llm_usage WHERE provider_id = 'p'") == 7
    # A second start leaves current-shape entries alone.
    with cache.write() as conn:
        conn.execute("INSERT INTO embeddings VALUES ('team-x', 'fp', 'document', 'sha', 1, x'00000000')")
    migrate_cache(cache)
    assert cache.scalar("SELECT COUNT(*) FROM embeddings") == 1


def test_embedding_and_llm_services_refuse_a_missing_team(ctx: AppContext) -> None:
    provider = ctx.providers.create("emb", "embedder", "builtin_hash", {})
    llm = ctx.providers.create("llm", "llm", "openai_compatible", {"base_url": "http://la.test/v1", "model": "c"})
    for missing in ("", None):
        with pytest.raises(MissingTeam):
            ctx.embeddings.embed(missing, provider.id, "query", ["x"])  # type: ignore[arg-type]
        with pytest.raises(MissingTeam):
            ctx.llm.complete_all(missing, llm.id, [])  # type: ignore[arg-type]
