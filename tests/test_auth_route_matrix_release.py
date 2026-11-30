"""An independent route permission oracle, with denied-request side-effect checks."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragcentre.accounts import SESSION_COOKIE
from ragcentre.api.app import create_app
from ragcentre.api.policy import ROUTES, Policy
from ragcentre.api.ui import is_api_path
from ragcentre.context import AppContext, open_context
from ragcentre.settings import Settings
from teams_support import first_team

# Explicit policy inventory. Never derive expected access from RequestGuard's allowlist.
PUBLIC = {
    ("GET", "/v1/health"),
    ("GET", "/v1/auth/config"),
    ("GET", "/v1/auth/whoami"),
    ("POST", "/v1/auth/setup"),
    ("POST", "/v1/auth/login"),
    ("GET", "/v1/auth/oidc/start"),
    ("GET", "/v1/auth/oidc/callback"),
    ("GET", "/v1/auth/setup-link/{token}"),
    ("POST", "/v1/auth/setup-link/{token}"),
}
READ = {
    ("GET", "/v1/provider-types"),
    ("GET", "/v1/teams"),
    ("GET", "/v1/corpora"),
    ("GET", "/v1/corpora/{corpus_id}"),
    ("GET", "/v1/corpora/{corpus_id}/documents"),
    ("GET", "/v1/corpora/{corpus_id}/pipelines"),
    ("GET", "/v1/documents/{document_id}"),
    ("GET", "/v1/documents/{document_id}/chunks"),
    ("GET", "/v1/documents/{document_id}/content"),
    ("GET", "/v1/documents/{document_id}/parsed"),
    ("GET", "/v1/documents/{document_id}/outline"),
    ("GET", "/v1/chunks/{chunk_id}"),
    ("GET", "/v1/pipelines/{pipeline_id}/status"),
    ("POST", "/v1/corpora/{corpus_id}/query"),
}
SESSION_ONLY = {
    ("POST", "/v1/auth/logout"),
    ("POST", "/v1/auth/password"),
    ("GET", "/v1/auth/me"),
    ("GET", "/v1/auth/csrf"),
    ("GET", "/v1/keys"),
    ("POST", "/v1/keys"),
    ("DELETE", "/v1/keys/{key_id}"),
}
FULL_ONLY = {
    ("GET", "/v1/providers"),
    ("GET", "/v1/providers/{provider_id}"),
    ("GET", "/v1/shared-providers"),
    ("POST", "/v1/shared-providers"),
    ("PUT", "/v1/providers/{provider_id}/teams/{team_id}"),
    ("DELETE", "/v1/providers/{provider_id}/teams/{team_id}"),
    ("POST", "/v1/admin/gc"),
    ("POST", "/v1/admin/cache/clear"),
    ("POST", "/v1/providers"),
    ("PATCH", "/v1/providers/{provider_id}"),
    ("DELETE", "/v1/providers/{provider_id}"),
    ("POST", "/v1/providers/{provider_id}/test"),
    ("PUT", "/v1/providers/{provider_id}/secrets/{key}"),
    ("DELETE", "/v1/providers/{provider_id}/secrets/{key}"),
    ("POST", "/v1/teams"),
    ("GET", "/v1/teams/{team_id}"),
    ("PATCH", "/v1/teams/{team_id}"),
    ("GET", "/v1/teams/{team_id}/audit"),
    ("GET", "/v1/teams/{team_id}/query-counts"),
    ("GET", "/v1/teams/{team_id}/usage"),
    ("GET", "/v1/teams/{team_id}/limits"),
    ("PUT", "/v1/teams/{team_id}/limits"),
    ("GET", "/v1/teams/{team_id}/provider-budgets/{provider_id}"),
    ("PUT", "/v1/teams/{team_id}/provider-budgets/{provider_id}"),
    ("GET", "/v1/audit"),
    ("GET", "/v1/users"),
    ("POST", "/v1/users"),
    ("GET", "/v1/users/{user_id}"),
    ("PATCH", "/v1/users/{user_id}"),
    ("GET", "/v1/users/{user_id}/keys"),
    ("POST", "/v1/users/{user_id}/setup-link"),
    ("GET", "/v1/teams/{team_id}/members"),
    ("GET", "/v1/teams/{team_id}/member-candidates"),
    ("PUT", "/v1/teams/{team_id}/members/{username}"),
    ("DELETE", "/v1/teams/{team_id}/members/{username}"),
    ("GET", "/v1/ocr-services"),
    ("POST", "/v1/ocr-services/scan"),
    ("POST", "/v1/providers/{provider_id}/ocr-check"),
    ("POST", "/v1/corpora"),
    ("PATCH", "/v1/corpora/{corpus_id}/metadata-schema"),
    ("PATCH", "/v1/corpora/{corpus_id}"),
    ("PUT", "/v1/corpora/{corpus_id}/active-pipeline"),
    ("POST", "/v1/corpora/{corpus_id}/pipelines"),
    ("GET", "/v1/pipelines/{pipeline_id}"),
    ("GET", "/v1/pipelines/{pipeline_id}/diff"),
    ("POST", "/v1/pipelines/{pipeline_id}/retry-failed"),
    ("POST", "/v1/pipelines/{pipeline_id}/archive"),
    ("POST", "/v1/corpora/{corpus_id}/documents"),
    ("PATCH", "/v1/documents/{document_id}"),
    ("DELETE", "/v1/documents/{document_id}"),
    ("PUT", "/v1/documents/{document_id}/content"),
    ("GET", "/v1/node-runs"),
    ("POST", "/v1/node-runs/{run_id}/retry"),
    ("POST", "/v1/corpora/{corpus_id}/eval/datasets"),
    ("GET", "/v1/corpora/{corpus_id}/eval/datasets"),
    ("GET", "/v1/eval/datasets/{dataset_id}"),
    ("DELETE", "/v1/eval/datasets/{dataset_id}"),
    ("GET", "/v1/eval/datasets/{dataset_id}/items"),
    ("GET", "/v1/corpora/{corpus_id}/eval/runs"),
    ("POST", "/v1/eval/runs"),
    ("GET", "/v1/eval/runs/{run_id}"),
    ("GET", "/v1/eval/runs/{run_id}/items"),
}
DOCS = {
    (method, path)
    for method in ("GET", "HEAD")
    for path in ("/v1/docs", "/v1/docs/oauth2-redirect", "/v1/openapi.json")
}
PROTECTED = READ | SESSION_ONLY | FULL_ONLY | DOCS


@pytest.fixture(scope="module")
def guarded(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[AppContext, dict[str, str]]]:
    ctx = open_context(
        Settings(
            data_dir=tmp_path_factory.mktemp("auth-route-matrix"),
            workers=0,
            discovery_urls="off",
        )
    )
    try:
        user = ctx.accounts.create_account("release-matrix", "", "release-matrix-password", team_name="main")
        session, _ = ctx.accounts.create_session(user["id"], expected_auth_version=user["auth_version"])
        read = ctx.accounts.create_key(
            "matrix-read", "read", team_id=first_team(ctx), created_by_user_id=ctx.accounts.account()["id"]
        )["key"]
        full = ctx.accounts.create_key(
            "matrix-full", "full", team_id=first_team(ctx), created_by_user_id=ctx.accounts.account()["id"]
        )["key"]
        yield ctx, {"session": session, "read": read, "full": full}
    finally:
        ctx.close()


def snapshot(ctx: AppContext) -> dict[str, list[tuple[Any, ...]]]:
    # Key usage timestamps are allowed bookkeeping; business-resource writes are not.
    tables = (
        "users",
        "local_credentials",
        "user_sessions",
        "teams",
        "corpora",
        "documents",
        "pipelines",
        "providers",
        "node_runs",
    )
    result = {table: [tuple(row) for row in ctx.db.all(f"SELECT * FROM {table} ORDER BY rowid")] for table in tables}
    result["api_keys"] = [
        tuple(row)
        for row in ctx.db.all(
            "SELECT id, name, scope, token_hash, team_id, created_by_user_id, expires_at, created_at FROM api_keys ORDER BY rowid"
        )
    ]
    return result


def test_every_openapi_operation_is_explicitly_classified() -> None:
    operations = {
        (method.upper(), path)
        for path, item in create_app(None).openapi()["paths"].items()
        for method in item
        if method in {"get", "post", "put", "patch", "delete", "head", "options"}
    }
    assert operations == PUBLIC | READ | SESSION_ONLY | FULL_ONLY


def test_policy_table_classifies_every_route_like_the_oracle() -> None:
    # The oracle sets above are the expectation; the table is what the guard reads.
    expected = (
        {r: {Policy.PUBLIC} for r in PUBLIC}
        | {r: {Policy.READ} for r in READ}
        | {r: {Policy.SESSION_ONLY} for r in SESSION_ONLY}
        | {r: {Policy.FULL, Policy.ADMIN} for r in FULL_ONLY | DOCS}
    )
    api_table = {(r.method, r.template): r.policy for r in ROUTES if is_api_path(r.template)}
    assert set(api_table) == set(expected)
    assert {route: policy for route, policy in api_table.items() if policy not in expected[route]} == {}


@pytest.mark.parametrize(
    ("method", "path", "credential"),
    [
        (method, path, credential)
        for method, path in sorted(PROTECTED)
        for credential in ("anonymous", "invalid", "read", "read_with_session")
        if not (credential.startswith("read") and (method, path) in READ)
    ],
)
def test_route_permission_denials(
    guarded: tuple[AppContext, dict[str, str]], method: str, path: str, credential: str
) -> None:
    ctx, secrets = guarded
    before = snapshot(ctx)
    headers = {}
    if credential == "invalid":
        headers = {"Authorization": "Bearer invalid-release-key"}
    elif credential.startswith("read"):
        headers = {"Authorization": f"Bearer {secrets['read']}"}
    if credential == "read_with_session":
        headers["Cookie"] = f"{SESSION_COOKIE}={secrets['session']}"
    concrete = re.sub(r"\{[^}]+\}", "missing-resource", path)
    with TestClient(create_app(ctx)) as client:
        response = client.request(method, concrete, headers=headers, json={"name": "must-not-exist"})
    expected = 403 if credential.startswith("read") else 401
    assert response.status_code == expected, (credential, method, path, response.status_code)
    if method != "HEAD":
        assert response.json()["error"]["code"] == ("forbidden" if expected == 403 else "unauthorized")
    assert snapshot(ctx) == before, "Denied requests must not mutate business resources"


@pytest.mark.parametrize(("method", "path"), sorted(SESSION_ONLY))
@pytest.mark.parametrize("credential", ["full"])
def test_bearer_cannot_manage_browser_credentials(
    guarded: tuple[AppContext, dict[str, str]], method: str, path: str, credential: str
) -> None:
    ctx, secrets = guarded
    before = snapshot(ctx)
    with TestClient(create_app(ctx)) as client:
        response = client.request(
            method,
            re.sub(r"\{[^}]+\}", "missing-resource", path),
            headers={"Authorization": f"Bearer {secrets[credential]}"},
            json={},
        )
    assert response.status_code == (403 if path.startswith("/v1/keys") else 401)
    assert snapshot(ctx) == before


def test_invalid_bearer_never_falls_back_to_session(guarded: tuple[AppContext, dict[str, str]]) -> None:
    ctx, secrets = guarded
    with TestClient(create_app(ctx)) as client:
        response = client.get(
            "/v1/corpora",
            headers={"Authorization": "Bearer invalid", "Cookie": f"{SESSION_COOKIE}={secrets['session']}"},
        )
    assert response.status_code == 401


@pytest.mark.parametrize("path", ["/v1/documents/{document_id}/outline", "/v1/chunks/{chunk_id}"])
def test_mcp_read_contract_endpoints_are_registered(path: str) -> None:
    assert "get" in create_app(None).openapi()["paths"].get(path, {}), (
        "Advertised MCP fetch endpoints must be implemented"
    )
