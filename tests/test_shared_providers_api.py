"""Team callers receive shared summaries; publishing and grant changes require an administrator."""

from __future__ import annotations

from teams_support import World, snapshot

SUMMARY_KEYS = {"id", "name", "kind", "type", "model", "shared", "dimensions", "capabilities", "options_schema"}


def test_shared_summary_and_management_boundaries(audit_world: World) -> None:
    w = audit_world
    response = w.call(
        "admin",
        "POST",
        "/v1/shared-providers",
        json={
            "name": "published-hash",
            "kind": "embedder",
            "type": "builtin_hash",
            "config": {"dimensions": 32},
        },
    )
    assert response.status_code == 201, response.text
    provider = response.json()
    assert provider["shared"] and provider["team_id"] is None
    path = f"/v1/providers/{provider['id']}"
    missing = path.replace(provider["id"], "absent")
    assert (
        w.call("a_owner", "GET", path).content.replace(provider["id"].encode(), b"absent")
        == w.call("a_owner", "GET", missing).content
    )
    assert w.call("admin", "PUT", f"{path}/teams/{w.teams['a']['id']}").status_code == 204
    for caller in ("a_owner", "a_editor", "a_viewer"):
        detail = w.call(caller, "GET", path)
        assert detail.status_code == 200, detail.text
        assert set(detail.json()) == SUMMARY_KEYS
        assert detail.json()["dimensions"] == 32
        listing = w.call(caller, "GET", "/v1/providers", team="a")
        assert listing.status_code == 200, listing.text
        assert set(next(p for p in listing.json()["items"] if p["id"] == provider["id"])) == SUMMARY_KEYS
    before = snapshot(w.ctx)
    edit = w.call("a_owner", "PATCH", path, json={"config": {"base_url": "http://127.0.0.1"}})
    assert edit.status_code == 403 and edit.json()["error"]["code"] == "forbidden"
    assert snapshot(w.ctx) == before
    for caller in ("a_owner", "a_editor", "a_viewer", "key_a_full"):
        assert (
            w.call(
                caller,
                "POST",
                "/v1/shared-providers",
                json={"name": "denied", "kind": "embedder", "type": "builtin_hash"},
            ).status_code
            == 403
        )
        assert w.call(caller, "PUT", f"{path}/teams/{w.teams['b']['id']}").status_code == 403
    assert w.call("b_owner", "GET", path).status_code == 404
    assert w.call("admin", "DELETE", f"{path}/teams/{w.teams['a']['id']}").status_code == 204
    assert w.call("a_owner", "GET", path).status_code == 404


def test_team_owners_create_and_manage_only_their_own_providers(audit_world: World) -> None:
    w = audit_world
    response = w.call(
        "a_owner",
        "POST",
        "/v1/providers",
        team="a",
        json={"name": "owned-hash", "kind": "embedder", "type": "builtin_hash"},
    )
    assert response.status_code == 201, response.text
    provider = response.json()
    assert provider["team_id"] == w.teams["a"]["id"] and not provider["shared"]
    path = f"/v1/providers/{provider['id']}"
    assert w.call("b_owner", "GET", path).status_code == 404
    assert w.call("a_editor", "GET", path).status_code == 200
    assert w.call("a_editor", "PATCH", path, json={"config": {}}).status_code == 403
    assert w.call("a_owner", "PATCH", path, json={"config": {}}).status_code == 200
    result = w.call("a_owner", "POST", f"{path}/test")
    assert result.status_code == 200, result.text
    assert set(result.json()) == {"ok", "outcome", "message"}
    assert result.json() == {"ok": True, "outcome": "other", "message": "Provider check passed."}
    assert w.call("a_owner", "DELETE", path).status_code == 204


def test_team_checks_hide_upstream_details_and_equate_refusal_with_timeout(audit_world: World, monkeypatch) -> None:
    import httpx

    w = audit_world
    failures = [
        (401, "rejected_credentials"),
        (403, "rejected_credentials"),
        (500, "other"),
        (httpx.ConnectError("refused at secret endpoint"), "unreachable"),
        (httpx.ReadTimeout("timed out at secret endpoint"), "unreachable"),
    ]
    responses = []
    for index, (failure, outcome) in enumerate(failures):

        def reply(request, failure=failure):
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, json={"error": "secret-upstream-text", "version": "secret-version"})

        monkeypatch.setattr(
            w.ctx, "http_client_factory", lambda **kw: httpx.Client(transport=httpx.MockTransport(reply), **kw)
        )
        row = w.ctx.providers.create(
            f"check-failure-{index}",
            "embedder",
            "openai_compatible",
            {"base_url": "http://provider.test", "model": "m"},
            team_id=w.teams["a"]["id"],
        )
        result = w.call("a_owner", "POST", f"/v1/providers/{row.id}/test").json()
        assert result == {
            "ok": False,
            "outcome": outcome,
            "message": "Provider check failed. Check the configuration or ask a platform administrator.",
        }
        responses.append(result)
    assert responses[-1] == responses[-2]


def test_publisher_list_names_the_teams_a_provider_is_enabled_for(audit_world: World) -> None:
    w = audit_world
    published = w.call(
        "admin",
        "POST",
        "/v1/shared-providers",
        json={"name": "matrix-hash", "kind": "embedder", "type": "builtin_hash", "config": {"dimensions": 32}},
    )
    assert published.status_code == 201, published.text
    assert published.json()["enabled_team_ids"] == []
    provider_id = published.json()["id"]
    team_a, team_b = w.teams["a"]["id"], w.teams["b"]["id"]
    for team in (team_b, team_a):
        assert w.call("admin", "PUT", f"/v1/providers/{provider_id}/teams/{team}").status_code == 204

    def listed() -> dict[str, object]:
        items = w.call("admin", "GET", "/v1/shared-providers").json()["items"]
        return next(p for p in items if p["id"] == provider_id)

    assert sorted(listed()["enabled_team_ids"]) == sorted([team_a, team_b])  # type: ignore[call-overload]
    assert w.call("admin", "DELETE", f"/v1/providers/{provider_id}/teams/{team_b}").status_code == 204
    assert listed()["enabled_team_ids"] == [team_a]
    assert w.call("a_owner", "GET", "/v1/shared-providers").status_code == 403
