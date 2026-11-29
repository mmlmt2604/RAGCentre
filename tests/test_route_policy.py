"""The route policy table lists exactly the routes the application registers."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import BaseRoute, Mount, Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from ragcentre.accounts import SESSION_COOKIE
from ragcentre.api.app import RequestGuard, create_app
from ragcentre.api.policy import POLICY, ROUTES, UI_TEMPLATE, WEBSOCKET, Policy, PolicyTable, RoutePolicy
from ragcentre.api.ui import UiApp, is_api_path
from ragcentre.context import AppContext, open_context
from ragcentre.settings import Settings
from teams_support import first_team

# Path parameters that are names, not stored resources, so a route needs no id entry for them.
NON_ID_PATH_PARAMS = {"key", "path", "token"}


@dataclass
class Registered:
    path_params: set[str] = field(default_factory=set)
    query_params: set[str] = field(default_factory=set)


def registered_routes(app: FastAPI) -> dict[tuple[str, str], Registered]:
    """Every (method, template) the application serves, and the parameters each declares.

    A route type this cannot read fails the test, so a new kind of route cannot slip past the table.
    """
    found: dict[tuple[str, str], Registered] = {}

    def add(methods: set[str], path: str, dependant: Any = None) -> None:
        info = Registered()
        if dependant is not None:
            info.path_params = {p.name for p in dependant.path_params}
            info.query_params = {q.name for q in dependant.query_params}
        for method in methods:
            assert (method, path) not in found, f"{method} {path} is registered twice"
            found[(method, path)] = info

    def visit(route: BaseRoute) -> None:
        if hasattr(route, "effective_candidates"):  # a router included under a prefix
            for child in route.effective_candidates():
                visit(child)
        elif hasattr(route, "original_route"):  # that router's routes, with the prefix applied
            original, effective = route.original_route, route
            if isinstance(original, APIRoute):
                add(set(effective.methods), effective.path, effective.dependant)
            elif isinstance(original, WebSocketRoute):
                add({WEBSOCKET}, effective.starlette_route.path)
            elif isinstance(original, Route):
                add(set(effective.starlette_route.methods or ()), effective.starlette_route.path)
            else:
                raise AssertionError(f"unrecognized included route {type(original).__name__}")
        elif isinstance(route, APIRoute):
            add(set(route.methods or ()), route.path, route.dependant)
        elif isinstance(route, WebSocketRoute):
            add({WEBSOCKET}, route.path)
        elif isinstance(route, Route):
            add(set(route.methods or ()), route.path)
        elif isinstance(route, Mount) and isinstance(route.app, UiApp):
            add({"GET", "HEAD"}, UI_TEMPLATE)
        else:
            raise AssertionError(f"unrecognized route {type(route).__name__}")

    for route in app.routes:
        visit(route)
    return found


def test_every_registered_route_has_a_policy_entry_and_every_entry_a_route() -> None:
    registered = set(registered_routes(create_app(None)))
    listed = {(r.method, r.template) for r in ROUTES}
    assert registered - listed == set(), "routes missing from the policy table"
    assert listed - registered == set(), "policy table entries with no registered route"


def test_a_route_added_to_the_app_is_missing_from_the_table() -> None:
    app = create_app(None)
    app.add_api_route("/v1/not-in-the-table", lambda: None, methods=["GET"])
    app.add_api_websocket_route("/v1/ws-not-in-the-table", lambda: None)
    missing = set(registered_routes(app)) - {(r.method, r.template) for r in ROUTES}
    assert missing == {("GET", "/v1/not-in-the-table"), (WEBSOCKET, "/v1/ws-not-in-the-table")}


def test_every_path_parameter_is_an_id_or_a_known_name() -> None:
    for route in ROUTES:
        template_params = set(re.findall(r"\{(\w+)(?::path)?\}", route.template))
        path_ids = {i.name for i in route.ids if i.source == "path"}
        assert template_params == path_ids | (template_params & NON_ID_PATH_PARAMS), route
        assert path_ids <= template_params, route


def test_listed_query_ids_are_declared_by_the_route() -> None:
    registered = registered_routes(create_app(None))
    for route in ROUTES:
        query_ids = {i.name for i in route.ids if i.source == "query"}
        assert query_ids <= registered[(route.method, route.template)].query_params, route


def test_templates_do_not_shadow_each_other() -> None:
    for route in ROUTES:
        concrete = re.sub(r"\{\w+(?::path)?\}", "x", route.template)
        assert POLICY.lookup(route.method, concrete) == route, route


def test_a_table_cannot_list_a_route_twice() -> None:
    with pytest.raises(ValueError):
        PolicyTable([RoutePolicy("GET", "/v1/a", Policy.FULL), RoutePolicy("GET", "/v1/a", Policy.READ)])


def test_public_routes_outside_v1_are_the_built_ui_reads() -> None:
    outside = {(r.method, r.template, r.policy) for r in ROUTES if not is_api_path(r.template)}
    assert outside == {("GET", UI_TEMPLATE, Policy.PUBLIC), ("HEAD", UI_TEMPLATE, Policy.PUBLIC)}
    assert POLICY.lookup("GET", "/assets/app.js") is not None
    assert POLICY.lookup("POST", "/assets/app.js") is None
    assert POLICY.lookup("GET", "/v1/unlisted") is None


@pytest.fixture
def ctx_with_account(tmp_path: Path) -> Iterator[tuple[AppContext, dict[str, str]]]:
    ctx = open_context(Settings(data_dir=tmp_path, workers=0, discovery_urls="off"))
    try:
        user = ctx.accounts.create_account("ws-policy", "", "ws-policy-password", team_name="main")
        session, _ = ctx.accounts.create_session(user["id"], expected_auth_version=user["auth_version"])
        yield (
            ctx,
            {
                "session": session,
                "full": ctx.accounts.create_key(
                    "ws-full", "full", team_id=first_team(ctx), created_by_user_id=ctx.accounts.account()["id"]
                )["key"],
                "read": ctx.accounts.create_key(
                    "ws-read", "read", team_id=first_team(ctx), created_by_user_id=ctx.accounts.account()["id"]
                )["key"],
            },
        )
    finally:
        ctx.close()


def _connect(app: Any, path: str, headers: dict[str, str] | None = None) -> str:
    """Open a WebSocket and report whether the guard let it through."""
    with TestClient(app) as client:
        try:
            with client.websocket_connect(path, headers=headers or {}) as socket:
                return str(socket.receive_text())
        except WebSocketDisconnect:
            return "refused"


async def _hello(socket: WebSocket) -> None:
    await socket.accept()
    await socket.send_text("hello")
    await socket.close()


def test_an_unlisted_websocket_route_refuses_an_anonymous_peer(
    ctx_with_account: tuple[AppContext, dict[str, str]],
) -> None:
    ctx, secrets = ctx_with_account
    app = create_app(ctx)
    app.add_api_websocket_route("/v1/throwaway-socket", _hello)
    assert _connect(app, "/v1/throwaway-socket") == "refused"
    assert _connect(app, "/v1/throwaway-socket", {"Authorization": f"Bearer {secrets['full']}"}) == "refused"


def test_an_unlisted_websocket_route_is_refused_even_before_any_account_exists(tmp_path: Path) -> None:
    ctx = open_context(Settings(data_dir=tmp_path, workers=0, discovery_urls="off"))
    try:
        app = create_app(ctx)
        app.add_api_websocket_route("/v1/throwaway-socket", _hello)
        assert _connect(app, "/v1/throwaway-socket") == "refused"
    finally:
        ctx.close()


@pytest.mark.parametrize(
    ("policy", "credential", "expected"),
    [
        (Policy.PUBLIC, None, "hello"),
        (Policy.FULL, None, "refused"),
        (Policy.FULL, "full", "hello"),
        (Policy.FULL, "read", "refused"),
        (Policy.FULL, "session", "refused"),
        (Policy.READ, "read", "hello"),
        (Policy.READ, "session", "refused"),
    ],
)
def test_a_listed_websocket_route_follows_its_policy(
    ctx_with_account: tuple[AppContext, dict[str, str]], policy: Policy, credential: str | None, expected: str
) -> None:
    ctx, secrets = ctx_with_account
    table = PolicyTable([RoutePolicy(WEBSOCKET, "/v1/listed-socket", policy)])
    inner = Starlette(routes=[WebSocketRoute("/v1/listed-socket", _hello)])
    headers = {}
    if credential == "session":
        headers["Cookie"] = f"{SESSION_COOKIE}={secrets['session']}"
    elif credential is not None:
        headers["Authorization"] = f"Bearer {secrets[credential]}"
    assert _connect(RequestGuard(inner, ctx, table), "/v1/listed-socket", headers) == expected


def test_lifespan_still_reaches_the_application(ctx_with_account: tuple[AppContext, dict[str, str]]) -> None:
    ctx, _ = ctx_with_account
    started: list[bool] = []

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        started.append(True)
        yield

    with TestClient(RequestGuard(Starlette(lifespan=lifespan), ctx)):
        assert started == [True]


# ---- capabilities ----------------------------------------------------------------------------------


def test_every_non_public_route_names_a_capability_or_is_open_to_any_authenticated_caller() -> None:
    from ragcentre.api.policy import ANY_AUTHENTICATED

    for route in ROUTES:
        if route.policy is Policy.PUBLIC or (route.method, route.template) in ANY_AUTHENTICATED:
            assert route.capability is None, route
        else:
            assert route.capability is not None, route
    assert {(r.method, r.template) for r in ROUTES} >= ANY_AUTHENTICATED


def test_a_route_without_a_capability_fails_when_the_table_loads() -> None:
    with pytest.raises(ValueError, match="needs a capability"):
        PolicyTable([RoutePolicy("GET", "/v1/forgot-the-capability", Policy.FULL)])
    PolicyTable([RoutePolicy("GET", "/v1/open", Policy.PUBLIC)])


def test_admin_routes_need_a_capability_only_platform_administrators_hold() -> None:
    from ragcentre.api.capabilities import PLATFORM_ONLY, ROLE_CAPABILITIES

    assert PLATFORM_ONLY.isdisjoint(set().union(*ROLE_CAPABILITIES.values()))
    for route in ROUTES:
        assert (route.policy is Policy.ADMIN) == (route.capability in PLATFORM_ONLY), route
