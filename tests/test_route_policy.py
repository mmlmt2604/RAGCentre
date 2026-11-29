"""The route policy table lists exactly the routes the application registers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute, Mount, Route, WebSocketRoute

from ragcentre.api.app import create_app
from ragcentre.api.policy import POLICY, ROUTES, UI_TEMPLATE, WEBSOCKET, Policy, PolicyTable, RoutePolicy
from ragcentre.api.ui import UiApp, is_api_path

# Path parameters that are names, not stored resources, so a route needs no id entry for them.
NON_ID_PATH_PARAMS = {"key", "path"}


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
