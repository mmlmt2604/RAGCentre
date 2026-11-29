"""The quota routes: who may set a team's limits and budgets, who may read a team's usage, and what is audited."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from audit_support import mark, one_row, rows_after
from ragcentre import quotas
from ragcentre.api.app import create_app
from ragcentre.context import open_context
from ragcentre.settings import Settings
from teams_support import World, build_world, snapshot


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    ctx = open_context(
        Settings(data_dir=tmp_path / "data", workers=0, discovery_urls="off", audit_denied_per_minute=10**6)
    )
    ctx.providers.create("shared-hash", "embedder", "builtin_hash", {}, shared=True)
    try:
        with TestClient(create_app(ctx)) as client:
            yield build_world(ctx, client)
    finally:
        ctx.close()


def shared_id(w: World) -> str:
    row = w.ctx.providers.by_name("shared-hash")
    assert row is not None
    return row.id


def put_limits(w: World, who: str, team: str, value: int | None) -> Any:
    return w.call(who, "PUT", f"/v1/teams/{w.teams[team]['id']}/limits", json={"ingest_concurrency": value})


def test_an_admin_pauses_one_team_and_reads_it_back(world: World) -> None:
    w = world
    a = w.teams["a"]["id"]
    before = mark(w)
    r = put_limits(w, "admin", "a", 0)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "team_id": a,
        "ingest_concurrency": 0,
        "default_ingest_concurrency": None,
        "effective_ingest_concurrency": 0,
        "paused": True,
    }
    row = one_row(w, before)
    assert (row["action"], row["team_id"], row["target_type"], row["target_id"], row["outcome"]) == (
        "team.limits_set",
        a,
        "team",
        a,
        "ok",
    )
    assert row["actor_id"] == w.users["admin"]
    got = w.call("admin", "GET", f"/v1/teams/{a}/limits").json()
    assert got["paused"] is True
    assert w.call("admin", "GET", f"/v1/teams/{w.teams['b']['id']}/limits").json()["ingest_concurrency"] is None
    reset = put_limits(w, "admin", "a", None)
    assert reset.json()["ingest_concurrency"] is None and reset.json()["paused"] is False


def test_the_deployment_default_shows_as_the_effective_cap(tmp_path: Path) -> None:
    ctx = open_context(Settings(data_dir=tmp_path / "data", workers=0, discovery_urls="off", team_ingest_concurrency=2))
    try:
        with TestClient(create_app(ctx)) as client:
            w = build_world(ctx, client)
            body = w.call("admin", "GET", f"/v1/teams/{w.teams['a']['id']}/limits").json()
            assert (body["ingest_concurrency"], body["default_ingest_concurrency"]) == (None, 2)
            assert body["effective_ingest_concurrency"] == 2 and body["paused"] is False
    finally:
        ctx.close()


@pytest.mark.parametrize("who", ["a_owner", "a_editor", "a_viewer", "b_owner", "a_and_b", "nobody"])
def test_nobody_but_a_platform_admin_sets_limits_or_budgets(world: World, who: str) -> None:
    w = world
    a, provider = w.teams["a"]["id"], shared_id(w)
    before, audit_before = snapshot(w.ctx), mark(w)
    for method, path, body in (
        ("PUT", f"/v1/teams/{a}/limits", {"ingest_concurrency": 1}),
        ("GET", f"/v1/teams/{a}/limits", None),
        ("PUT", f"/v1/teams/{a}/provider-budgets/{provider}", {"daily_token_budget": 1}),
        ("GET", f"/v1/teams/{a}/provider-budgets/{provider}", None),
    ):
        r = w.call(who, method, path, **({"json": body} if body is not None else {}))
        assert r.status_code == 403, (who, method, path, r.status_code)
        assert r.json()["error"]["message"].startswith("Only platform administrators can")
    assert snapshot(w.ctx) == before
    assert {r["action"] for r in rows_after(w, audit_before)} == {"denied"}


@pytest.mark.parametrize("who", ["key_a_full", "key_a_read"])
def test_a_key_cannot_set_limits(world: World, who: str) -> None:
    r = put_limits(world, who, "a", 1)
    assert r.status_code == 403


def test_limits_validate_their_input_and_the_team(world: World) -> None:
    w = world
    a = w.teams["a"]["id"]
    for bad in (-1, 1001, "many", 1.5):
        r = w.call("admin", "PUT", f"/v1/teams/{a}/limits", json={"ingest_concurrency": bad})
        assert r.status_code == 422, (bad, r.text)
    assert w.call("admin", "PUT", f"/v1/teams/{a}/limits", json={}).status_code == 422  # a full replace
    assert w.call("admin", "PUT", f"/v1/teams/{a}/limits", json={"ingest_concurrency": 1, "x": 1}).status_code == 422
    assert w.call("admin", "PUT", "/v1/teams/no-such-team/limits", json={"ingest_concurrency": 1}).status_code == 404
    assert w.call("admin", "GET", "/v1/teams/no-such-team/limits").status_code == 404


def test_an_admin_sets_a_budget_on_a_shared_provider(world: World) -> None:
    w = world
    a, provider = w.teams["a"]["id"], shared_id(w)
    before = mark(w)
    r = w.call("admin", "PUT", f"/v1/teams/{a}/provider-budgets/{provider}", json={"daily_token_budget": 5000})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "team_id": a,
        "provider_id": provider,
        "provider_name": "shared-hash",
        "daily_token_budget": 5000,
    }
    row = one_row(w, before)
    assert (row["action"], row["team_id"], row["target_type"], row["target_id"]) == (
        "team.budget_set",
        a,
        "provider",
        provider,
    )
    assert w.call("admin", "GET", f"/v1/teams/{a}/provider-budgets/{provider}").json()["daily_token_budget"] == 5000
    # The other team has no budget on the same provider.
    other = w.call("admin", "GET", f"/v1/teams/{w.teams['b']['id']}/provider-budgets/{provider}")
    assert other.json()["daily_token_budget"] is None
    lifted = w.call("admin", "PUT", f"/v1/teams/{a}/provider-budgets/{provider}", json={"daily_token_budget": None})
    assert lifted.json()["daily_token_budget"] is None


def test_a_budget_needs_a_shared_provider_and_valid_ids(world: World) -> None:
    w = world
    a = w.teams["a"]["id"]
    own = w.ctx.providers.create("a-own", "embedder", "builtin_hash", {}, team_id=a).id
    audit_before = mark(w)
    r = w.call("admin", "PUT", f"/v1/teams/{a}/provider-budgets/{own}", json={"daily_token_budget": 1})
    assert r.status_code == 422 and "not a shared provider" in r.json()["error"]["message"]
    assert rows_after(w, audit_before) == []  # nothing changed, so nothing is audited
    path = f"/v1/teams/{a}/provider-budgets/{shared_id(w)}"
    assert w.call("admin", "PUT", path, json={"daily_token_budget": -5}).status_code == 422
    assert (
        w.call("admin", "PUT", f"/v1/teams/{a}/provider-budgets/no-such", json={"daily_token_budget": 1}).status_code
        == 404
    )
    assert (
        w.call(
            "admin", "PUT", f"/v1/teams/nope/provider-budgets/{shared_id(w)}", json={"daily_token_budget": 1}
        ).status_code
        == 404
    )


def test_an_owner_reads_only_their_own_teams_usage(world: World) -> None:
    w = world
    a, b, provider = w.teams["a"]["id"], w.teams["b"]["id"], shared_id(w)
    quotas.charge(w.ctx.db, a, provider, 120, calls=3)
    quotas.charge(w.ctx.db, b, provider, 9876543, calls=2718281)  # the other team's spend must never appear in A's view
    quotas.set_budget(w.ctx.db, a, provider, 500)
    quotas.set_budget(w.ctx.db, b, provider, 31415926)
    quotas.set_ingest_concurrency(w.ctx.db, a, 2)
    body = w.call("a_owner", "GET", f"/v1/teams/{a}/usage").json()
    assert body["team_id"] == a and body["ingest_concurrency"] == 2 and body["paused"] is False
    assert body["budgets"] == [
        {"provider_id": provider, "provider_name": "shared-hash", "daily_token_budget": 500, "used_today": 120}
    ]
    assert [(u["provider_name"], u["tokens"], u["calls"]) for u in body["usage"]] == [("shared-hash", 120, 3)]
    for hidden in ("9876543", "31415926", "2718281", b):
        assert hidden not in str(body)
    admin = w.call("admin", "GET", f"/v1/teams/{b}/usage").json()
    assert admin["usage"][0]["tokens"] == 9876543 and admin["budgets"][0]["daily_token_budget"] == 31415926


def test_usage_is_closed_to_other_teams_viewers_editors_and_keys(world: World) -> None:
    w = world
    a = w.teams["a"]["id"]
    expected = {
        "a_owner": 200,
        "admin": 200,
        "a_and_b": 403,  # a viewer in A
        "a_viewer": 403,
        "a_editor": 403,
        "b_owner": 404,
        "nobody": 404,
        "key_a_full": 403,
        "key_b_full": 403,  # a key never holds usage:read, in any team
    }
    for who, status in expected.items():
        assert w.call(who, "GET", f"/v1/teams/{a}/usage").status_code == status, who
    missing = w.call("b_owner", "GET", "/v1/teams/not-a-team/usage")
    foreign = w.call("b_owner", "GET", f"/v1/teams/{a}/usage")
    assert missing.status_code == foreign.status_code == 404
    assert missing.json()["error"]["message"].replace("not-a-team", "<id>") == foreign.json()["error"][
        "message"
    ].replace(a, "<id>")


def test_usage_shows_the_queue_of_the_team(world: World) -> None:
    w = world
    a = w.teams["a"]["id"]
    from ragcentre.queue.claims import claim_run
    from test_team_fair_claims import seed_runs

    seed_runs(w.ctx, a, 3)
    assert claim_run(w.ctx, "w") is not None
    body = w.call("a_owner", "GET", f"/v1/teams/{a}/usage").json()
    assert (body["running_runs"], body["queued_runs"]) == (1, 2)
    assert w.call("b_owner", "GET", f"/v1/teams/{w.teams['b']['id']}/usage").json()["queued_runs"] == 0
