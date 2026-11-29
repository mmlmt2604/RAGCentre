from __future__ import annotations

from fastapi.testclient import TestClient

from teams_support import World

PASSWORD = "correct-horse-battery-staple"


def _setup(client: TestClient) -> dict:
    resp = client.post(
        "/v1/auth/setup", json={"team_name": "main", "username": "alice", "display_name": "Alice", "password": PASSWORD}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _create_key(client: TestClient, csrf: str, name: str = "mcp", scope: str = "read") -> dict:
    resp = client.post(
        "/v1/keys",
        json={"name": name, "scope": scope},
        headers={"X-RAGCentre-CSRF": csrf, "X-RAGCentre-Team-ID": "main"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_create_list_and_revoke_keys(client: TestClient) -> None:
    body = _setup(client)
    csrf = body["csrf"]

    created = _create_key(client, csrf, "claude-mcp", "read")
    assert created["name"] == "claude-mcp"
    assert created["scope"] == "read"
    assert created["key"]

    listed = client.get("/v1/keys", headers={"X-RAGCentre-Team-ID": "main"}).json()["items"]
    assert [k["name"] for k in listed] == ["claude-mcp"]
    # The secret is never returned by the list.
    assert all("key" not in k for k in listed)

    assert (
        client.delete(
            f"/v1/keys/{created['id']}", headers={"X-RAGCentre-CSRF": csrf, "X-RAGCentre-Team-ID": "main"}
        ).status_code
        == 204
    )
    assert client.get("/v1/keys", headers={"X-RAGCentre-Team-ID": "main"}).json()["items"] == []


def test_keys_endpoints_are_session_only(client: TestClient) -> None:
    # No account yet: the loopback dev guard is open, but the endpoint still demands a session.
    assert client.get("/v1/keys").status_code == 401

    _setup(client)
    csrf = client.get("/v1/auth/csrf").json()["token"]
    full = _create_key(client, csrf, "cli", "full")
    headers = {"Authorization": f"Bearer {full['key']}"}
    # A full key is also rejected: key management is a browser-session action.
    denied = client.get("/v1/keys", headers=headers)
    assert denied.status_code == 403
    assert denied.json()["error"] == {
        "code": "forbidden",
        "message": "This key cannot manage personal API keys. Viewers, editors and owners can, signed in with a browser session.",
    }


def test_read_key_is_confined_to_read_routes(client: TestClient) -> None:
    body = _setup(client)
    read = _create_key(client, body["csrf"], "mcp", "read")
    headers = {"Authorization": f"Bearer {read['key']}"}

    assert client.get("/v1/auth/whoami", headers=headers).json() == {
        "scope": "read",
        "kind": "key",
        "key_id": read["id"],
        "key_name": read["name"],
        "expires_at": read["expires_at"],
        "role_cap": "platform_admin",
        "effective_scope": "read",
        "team_slug": "main",
        "team_id": "team-main",
        "team_name": "main",
    }
    assert client.get("/v1/corpora", headers=headers).status_code == 200
    # Read keys cannot read providers, admin, node runs, eval, or anything else.
    assert client.get("/v1/providers", headers=headers).status_code == 403
    assert client.get("/v1/node-runs", headers=headers).status_code == 403
    # Read keys cannot mutate.
    assert client.post("/v1/corpora", json={"name": "c"}, headers=headers).status_code == 403


def test_full_key_can_manage_resources(client: TestClient) -> None:
    body = _setup(client)
    full = _create_key(client, body["csrf"], "cli", "full")
    headers = {"Authorization": f"Bearer {full['key']}"}

    assert client.get("/v1/auth/whoami", headers=headers).json() == {
        "scope": "full",
        "kind": "key",
        "key_id": full["id"],
        "key_name": full["name"],
        "expires_at": full["expires_at"],
        "role_cap": "platform_admin",
        "effective_scope": "full",
        "team_slug": "main",
        "team_id": "team-main",
        "team_name": "main",
    }
    # A key never manages providers, whatever its scope.
    assert client.get("/v1/providers", headers=headers).status_code == 403
    assert client.post("/v1/corpora", json={"name": "c"}, headers=headers).status_code == 201


def test_a_users_keys_across_teams_are_listed_for_administrators_only(audit_world: World) -> None:
    w = audit_world
    owner_id = w.users["a_and_b"]
    for slug in ("a", "b"):
        made = w.call("a_and_b", "POST", "/v1/keys", team=slug, json={"name": f"{slug}-service", "scope": "read"})
        assert made.status_code == 201, made.text
    listed = w.call("admin", "GET", f"/v1/users/{owner_id}/keys")
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert sorted(k["team_slug"] for k in items) == ["a", "b"]
    assert {k["creator_username"] for k in items} == {"a_and_b"}
    assert all("key" not in k and "token_hash" not in k for k in items)
    assert w.call("a_owner", "GET", f"/v1/users/{owner_id}/keys").status_code == 403
    assert w.call("admin", "GET", "/v1/users/absent/keys").status_code == 404
    w.call("admin", "PATCH", f"/v1/users/{owner_id}", json={"status": "disabled"})
    assert w.call("admin", "GET", f"/v1/users/{owner_id}/keys").json()["items"] == []
