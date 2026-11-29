"""Team-owned providers use only transports with connect-time egress enforcement.

Native vector and database clients dial their destinations themselves, so they exist only as
platform-published shared providers. Every provider type is classified, and a type nobody has
classified is treated as a native remote one.
"""

from __future__ import annotations

import dataclasses
import json
import socket
from collections.abc import Iterator
from typing import Any

import pytest

from ragcentre.context import AppContext
from ragcentre.errors import ExecutionError, ValidationFailed
from ragcentre.hashing import new_id
from ragcentre.pipeline.planner import plan
from ragcentre.providers.registry import provider_types
from ragcentre.providers.transport import TRANSPORTS, Transport, transport_of
from ragcentre.timeutil import now_iso
from teams_support import World, snapshot
from test_m5_pipelines import _base_pipeline, _corpus

Key = tuple[str, str]

# The decision, stated explicitly so a change to the table shows up here.
NATIVE_REMOTE_TYPES = {
    ("vector_store", name)
    for name in (
        "qdrant",
        "pgvector",
        "lancedb",
        "redis",
        "weaviate",
        "elasticsearch",
        "opensearch",
        "milvus",
        "pinecone",
        "mongodb",
    )
}
TEAM_TYPES = {
    ("parser", "builtin_text"): Transport.BUILTIN,
    ("parser", "http"): Transport.CHECKED_HTTP,
    ("chunker", "http"): Transport.CHECKED_HTTP,
    ("embedder", "builtin_hash"): Transport.BUILTIN,
    ("embedder", "openai_compatible"): Transport.CHECKED_HTTP,
    ("reranker", "http"): Transport.CHECKED_HTTP,
    ("llm", "openai_compatible"): Transport.CHECKED_HTTP,
    ("vector_store", "http"): Transport.CHECKED_HTTP,
    ("vector_store", "sqlite_vec"): Transport.LOCAL_STORE,
    ("vector_store", "chroma"): Transport.LOCAL_STORE,
}
HOST = "native-store.example.test"  # looks public; never resolved to anything
# A valid configuration for each native type, so a new type needs a decision here too.
CONFIGS: dict[Key, dict[str, Any]] = {
    ("vector_store", "qdrant"): {"url": f"http://{HOST}:6333"},
    ("vector_store", "pgvector"): {"host": HOST},
    ("vector_store", "lancedb"): {"uri": "s3://bucket/path"},
    ("vector_store", "redis"): {"url": f"redis://{HOST}:6379"},
    ("vector_store", "weaviate"): {"url": f"http://{HOST}:8080"},
    ("vector_store", "elasticsearch"): {"url": f"https://{HOST}:9200"},
    ("vector_store", "opensearch"): {"url": f"https://{HOST}:9200"},
    ("vector_store", "milvus"): {"uri": f"http://{HOST}:19530"},
    ("vector_store", "pinecone"): {"index_name": "docs", "index_host": f"https://{HOST}"},
    ("vector_store", "mongodb"): {},
}
NATIVE = sorted(k for k in provider_types() if transport_of(*k) is Transport.NATIVE_REMOTE)
REFUSAL = "platform-published shared provider"


# ---- the classification -----------------------------------------------------------------------------


def test_every_registered_type_is_classified_and_no_entry_is_stale() -> None:
    registered = set(provider_types())
    assert registered - set(TRANSPORTS) == set(), "classify the new provider type in providers/transport.py"
    assert set(TRANSPORTS) - registered == set(), "classification names a type that is not registered"


def test_the_classification_is_the_decided_one() -> None:
    assert set(NATIVE) == NATIVE_REMOTE_TYPES
    assert {k: transport_of(*k) for k in TEAM_TYPES} == TEAM_TYPES
    assert set(CONFIGS) == NATIVE_REMOTE_TYPES


def test_unclassified_types_and_remote_modes_fail_closed() -> None:
    assert transport_of("vector_store", "brand_new") is Transport.NATIVE_REMOTE
    assert transport_of("llm", "bedrock") is Transport.NATIVE_REMOTE
    assert transport_of("vector_store", "chroma", {"mode": "local"}) is Transport.LOCAL_STORE
    assert transport_of("vector_store", "chroma", {}) is Transport.LOCAL_STORE
    for mode in ("http", "cloud", "anything"):
        assert transport_of("vector_store", "chroma", {"mode": mode}) is Transport.NATIVE_REMOTE


def test_provider_types_report_their_transport(audit_world: World) -> None:
    w = audit_world
    items = w.call("a_owner", "GET", "/v1/provider-types?limit=200").json()["items"]
    assert {(t["kind"], t["type"]): t["transport"] for t in items} == {
        k: transport_of(*k).value for k in provider_types()
    }
    chroma = next(t for t in items if t["type"] == "chroma")
    assert chroma["team_config_limits"] == {"mode": ["local"]}
    assert all(t["team_config_limits"] == {} for t in items if t["type"] != "chroma")


# ---- the API boundary --------------------------------------------------------------------------------


def _name(key: Key) -> str:
    return f"n-{key[1]}"


def _insert(ctx: AppContext, key: Key, *, team_id: str | None, shared: bool = False, config: Any = None) -> str:
    """A row as an old release or a migration would have left it, bypassing every check."""
    provider_id = new_id()
    now = now_iso()
    ctx.db.execute(
        "INSERT INTO providers (id, name, team_id, shared, kind, type, config, fingerprint, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            provider_id,
            _name(key),
            team_id,
            int(shared),
            key[0],
            key[1],
            json.dumps(config if config is not None else CONFIGS[key]),
            "fp",
            now,
            now,
        ),
    )
    return provider_id


@pytest.fixture
def spy_factories(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Key]]:
    """Replace every native type's factory with one that records the build and returns a sentinel."""
    built: list[Key] = []
    registry = provider_types()
    for key in NATIVE:

        def factory(config: Any, secrets: Any, env: Any, key: Key = key) -> object:
            built.append(key)
            return object()

        monkeypatch.setitem(registry, key, dataclasses.replace(registry[key], factory=factory))
    yield built


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, list[Any]]]:
    seen: dict[str, list[Any]] = {"resolved": [], "dialed": []}
    real = socket.getaddrinfo

    def resolve(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host == HOST:
            seen["resolved"].append(host)
        return real(host, *args, **kwargs)

    def dial(sock: Any, destination: Any) -> None:
        seen["dialed"].append(destination)
        raise AssertionError("a provider attempted a network connection")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", dial)
    yield seen


@pytest.fixture
def cleanup(audit_world: World) -> Iterator[None]:
    yield
    audit_world.ctx.db.execute("DELETE FROM providers WHERE name LIKE 'n-%' OR name LIKE 'ok-%'")


@pytest.mark.parametrize("key", NATIVE, ids=lambda k: k[1])
def test_team_owner_and_editor_cannot_create_a_native_remote_provider(
    audit_world: World, key: Key, no_network: dict[str, list[Any]], spy_factories: list[Key], cleanup: None
) -> None:
    w = audit_world
    body = {"name": _name(key), "kind": key[0], "type": key[1], "config": CONFIGS[key]}
    before = snapshot(w.ctx)
    owner = w.call("a_owner", "POST", "/v1/providers", team="a", json=body)
    assert owner.status_code == 422, owner.text
    assert REFUSAL in owner.json()["error"]["message"] and "administrator" in owner.json()["error"]["message"]
    for caller in ("a_editor", "a_viewer"):
        assert w.call(caller, "POST", "/v1/providers", team="a", json=body).status_code == 403
    assert w.call("key_a_full", "POST", "/v1/providers", json=body).status_code == 403
    assert snapshot(w.ctx) == before
    # The refusal comes before any destination lookup, connection or client construction.
    assert no_network == {"resolved": [], "dialed": []} and spy_factories == []


@pytest.mark.parametrize("key", NATIVE, ids=lambda k: k[1])
def test_a_native_remote_row_owned_by_a_team_cannot_be_updated_tested_or_used(
    audit_world: World, key: Key, no_network: dict[str, list[Any]], spy_factories: list[Key], cleanup: None
) -> None:
    w = audit_world
    team = w.teams["a"]["id"]
    provider_id = _insert(w.ctx, key, team_id=team)
    path = f"/v1/providers/{provider_id}"
    before = snapshot(w.ctx)
    for call in (("PATCH", path, {"json": {"config": {}}}), ("POST", f"{path}/test", {})):
        refused = w.call("a_owner", call[0], call[1], team="a", **call[2])
        assert refused.status_code == 422 and REFUSAL in refused.json()["error"]["message"], refused.text
        assert w.call("a_editor", call[0], call[1], team="a", **call[2]).status_code == 403
    assert snapshot(w.ctx) == before
    # Resolution and runtime fail closed for the row, whoever asks and however they got there.
    with pytest.raises(ValidationFailed, match=REFUSAL):
        w.ctx.providers.for_team(team, provider_id)
    with pytest.raises(ExecutionError, match=REFUSAL):
        w.ctx.providers.instance(provider_id)
    with pytest.raises(ValidationFailed, match=REFUSAL), w.ctx.providers.lease(provider_id, team_id=team):
        raise AssertionError("the lease must not open")
    with pytest.raises(ExecutionError, match=REFUSAL), w.ctx.providers.lease(provider_id):  # a caller with no team
        raise AssertionError("the lease must not open")
    with pytest.raises(ValidationFailed, match=REFUSAL):
        w.ctx.providers.test(provider_id)
    assert no_network == {"resolved": [], "dialed": []} and spy_factories == []


@pytest.mark.parametrize("key", NATIVE, ids=lambda k: k[1])
def test_admin_publishes_a_native_remote_provider_and_a_team_uses_it(
    audit_world: World, key: Key, spy_factories: list[Key], cleanup: None
) -> None:
    w = audit_world
    team = w.teams["a"]["id"]
    body = {"name": _name(key), "kind": key[0], "type": key[1], "config": CONFIGS[key]}
    published = w.call("admin", "POST", "/v1/shared-providers", json=body)
    assert published.status_code == 201, published.text
    provider_id = published.json()["id"]
    assert published.json()["shared"] and published.json()["team_id"] is None
    path = f"/v1/providers/{provider_id}"
    assert w.call("a_owner", "GET", path).status_code == 404  # not enabled yet
    assert w.call("admin", "PUT", f"{path}/teams/{team}").status_code == 204
    summary = w.call("a_editor", "GET", path)
    assert summary.status_code == 200 and "config" not in summary.json()
    assert _name(key) in {p["name"] for p in w.call("a_editor", "GET", "/v1/providers", team="a").json()["items"]}
    assert w.ctx.providers.for_team(team, provider_id).id == provider_id
    with w.ctx.providers.lease(provider_id, team_id=team) as instance:
        assert instance is not None
    assert spy_factories == [key]
    assert w.call("b_owner", "GET", path).status_code == 404
    with pytest.raises(ValidationFailed):
        w.ctx.providers.for_team(w.teams["b"]["id"], provider_id)


def test_remote_chroma_is_refused_for_a_team_and_local_chroma_is_not(audit_world: World, cleanup: None) -> None:
    w = audit_world
    for mode, extra in (("http", {"host": HOST}), ("cloud", {})):
        body = {"name": "n-chroma", "kind": "vector_store", "type": "chroma", "config": {"mode": mode, **extra}}
        refused = w.call("a_owner", "POST", "/v1/providers", team="a", json=body)
        assert refused.status_code == 422 and REFUSAL in refused.json()["error"]["message"], refused.text
    body = {"name": "n-chroma", "kind": "vector_store", "type": "chroma", "config": {"mode": "local"}}
    created = w.call("a_owner", "POST", "/v1/providers", team="a", json=body)
    assert created.status_code == 201, created.text
    assert created.json()["config"]["path"] == f"{w.teams['a']['id']}/n-chroma"
    # A local store cannot be turned into a remote one afterwards.
    before = snapshot(w.ctx)
    for patch in ({"mode": "http", "host": HOST}, {"mode": "cloud"}):
        refused = w.call("a_owner", "PATCH", f"/v1/providers/{created.json()['id']}", team="a", json={"config": patch})
        assert refused.status_code in (409, 422), refused.text
    assert snapshot(w.ctx) == before
    # An administrator can publish a remote Chroma as a shared provider.
    shared = {"name": "n-chroma", "kind": "vector_store", "type": "chroma", "config": {"mode": "http", "host": HOST}}
    assert w.call("admin", "POST", "/v1/shared-providers", json=shared).status_code == 201


def test_team_owned_chroma_row_in_remote_mode_fails_closed(
    audit_world: World, no_network: dict[str, list[Any]], cleanup: None
) -> None:
    w = audit_world
    key = ("vector_store", "chroma")
    provider_id = _insert(w.ctx, key, team_id=w.teams["a"]["id"], config={"mode": "http", "host": HOST})
    with pytest.raises(ExecutionError, match=REFUSAL):
        w.ctx.providers.instance(provider_id)
    assert no_network == {"resolved": [], "dialed": []}


def test_checked_http_builtin_and_local_providers_still_work_for_a_team(audit_world: World, cleanup: None) -> None:
    w = audit_world
    team = w.teams["a"]["id"]
    cases = [
        ("ok-embed", "embedder", "openai_compatible", {"base_url": "http://embed.example.test/v1", "model": "m"}),
        ("ok-rerank", "reranker", "http", {"base_url": "http://rerank.example.test", "model": "m"}),
        ("ok-llm", "llm", "openai_compatible", {"base_url": "http://llm.example.test/v1", "model": "m"}),
        ("ok-hash", "embedder", "builtin_hash", {}),
        ("ok-sqlite", "vector_store", "sqlite_vec", {}),
    ]
    for name, kind, type_, config in cases:
        body = {"name": name, "kind": kind, "type": type_, "config": config}
        created = w.call("a_owner", "POST", "/v1/providers", team="a", json=body)
        assert created.status_code == 201, created.text
        assert created.json()["team_id"] == team
    store = w.ctx.providers.by_name("ok-sqlite")
    assert store is not None and store.config["path"] == f"{team}/ok-sqlite"
    with w.ctx.providers.lease(store.id, team_id=team) as opened:
        assert opened.path == w.ctx.settings.data_dir / "stores" / team / "ok-sqlite"
    hashed = w.ctx.providers.by_name("ok-hash")
    assert hashed is not None
    assert w.call("a_owner", "POST", f"/v1/providers/{hashed.id}/test", team="a").json()["ok"] is True


def test_the_dial_in_the_egress_proof_is_unreachable_for_a_team_provider(
    ctx: AppContext, no_network: dict[str, list[Any]]
) -> None:
    """A team provider for a public-looking Redis host used to resolve to a public address twice,
    then to loopback for the client's own connection."""
    with pytest.raises(ValidationFailed, match=REFUSAL):
        ctx.providers.create("native", "vector_store", "redis", {"url": f"redis://{HOST}:6379"}, team_id="team-main")
    with pytest.raises(ValidationFailed, match=REFUSAL):
        ctx.providers.create("native", "vector_store", "redis", {"url": f"redis://{HOST}:6379"})  # sole team
    assert ctx.db.scalar("SELECT COUNT(*) FROM providers WHERE name = 'native'") == 0
    row = _insert(ctx, ("vector_store", "redis"), team_id="team-main")
    with pytest.raises(ExecutionError):
        ctx.providers.store(row)
    assert no_network == {"resolved": [], "dialed": []}
    # The same configuration remains available to the platform.
    shared = ctx.providers.create("native", "vector_store", "redis", {"url": f"redis://{HOST}:6379"}, shared=True)
    assert shared.shared


def test_planning_refuses_a_pre_existing_native_team_provider(ctx: AppContext) -> None:
    corpus = _corpus(ctx)
    ctx.providers.create("hash", "embedder", "builtin_hash", {}, team_id="team-main")
    raw = _base_pipeline()
    raw["nodes"][0]["routes"] = [{"mime": "*/*", "provider": "builtin-text"}]
    key = ("vector_store", "redis")
    row = _insert(ctx, key, team_id="team-main")
    ctx.db.execute("UPDATE providers SET name = 'store' WHERE id = ?", (row,))
    refused = plan(ctx, corpus, raw)
    assert not refused["valid"]
    assert REFUSAL in json.dumps(refused)
    ctx.db.execute("DELETE FROM providers WHERE id = ?", (row,))
    ctx.providers.create("store", "vector_store", "sqlite_vec", {}, team_id="team-main")
    assert plan(ctx, corpus, raw)["valid"]
