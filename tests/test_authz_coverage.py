"""Every route that loads a corpus-scoped id from the path, query or body authorizes it through ``authz``.

The check reads each handler's signature and source. Roles are not enforced yet, so a missing call would
not fail any request today; this test keeps the call sites complete until it does.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
import typing
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel

from ragcentre.api.deps import get_team, get_team_or_none
from ragcentre.api.policy import POLICY, IdRef
from ragcentre.api.routers import ROUTERS

# Parameter and body-field names that carry a corpus-scoped id.
SCOPED = {
    "corpus_id",
    "document_id",
    "pipeline_id",
    "dataset_id",
    "run_id",
    "chunk_id",
    "against",
    "pipeline_ids",
    "a",
    "b",
}
# Names that mean something only inside an already authorized resource: covered once that resource is.
LOCAL_TO = {"node_id": "pipeline_id"}
# Ids of resources that are not corpus-scoped. Teams are selected by header; keys and providers have their own PRs.
OTHER = {"team_id", "provider_id", "key_id", "user_id", "username", "nodes[].provider"}


def dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def covered_refs(func: Callable[..., Any]) -> set[str]:
    """Names (``corpus_id``, ``body.pipeline_ids``) passed to an ``authz.require_*`` call in the handler."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and (it := dotted(node.iter)):
            aliases[node.target.id] = it
    covered: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr.startswith("require_")
            and dotted(node.func.value) == "authz"
        ):
            for arg in [*node.args, *(k.value for k in node.keywords if k.arg != "message")]:
                for sub in ast.walk(arg):
                    if (name := dotted(sub)) is not None:
                        covered.add(aliases.get(name, name))
    if "pipeline_id" in covered:
        covered |= {name for name, parent in LOCAL_TO.items() if parent == "pipeline_id"}
    return covered


def required_refs(func: Callable[..., Any]) -> set[str]:
    """Corpus-scoped ids the handler receives: parameters by name, body models as ``param.field``."""
    required: set[str] = set()
    hints = typing.get_type_hints(func)
    for name in inspect.signature(func).parameters:
        if name in SCOPED or name in LOCAL_TO:
            required.add(name)
        hint = hints.get(name)
        if isinstance(hint, type) and issubclass(hint, BaseModel):
            required |= {f"{name}.{field}" for field in hint.model_fields if field in SCOPED}
    return required


def uncovered(func: Callable[..., Any]) -> set[str]:
    return required_refs(func) - covered_refs(func)


def api_routes() -> list[tuple[str, str, APIRoute]]:
    return [
        (method, f"/v1{route.path}", route)
        for router in ROUTERS
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in sorted(route.methods)
    ]


def _policy_names(ids: tuple[IdRef, ...], source: str) -> set[str]:
    return {i.name for i in ids if i.source == source}


@pytest.mark.parametrize(("method", "path", "route"), api_routes(), ids=lambda v: v if isinstance(v, str) else "")
def test_handler_authorizes_every_corpus_scoped_id_it_loads(method: str, path: str, route: APIRoute) -> None:
    assert uncovered(route.endpoint) == set(), f"{method} {path} loads an id without calling authz.require_*"


@pytest.mark.parametrize(("method", "path", "route"), api_routes(), ids=lambda v: v if isinstance(v, str) else "")
def test_policy_table_lists_the_ids_the_handler_resolves(method: str, path: str, route: APIRoute) -> None:
    entry = POLICY.lookup(method, path)
    assert entry is not None and entry.template == path, f"{method} {path} is not in the policy table"
    required = required_refs(route.endpoint)
    handler_params = {r for r in required if "." not in r}
    handler_body = {r.split(".", 1)[1] for r in required if "." in r}
    listed_params = (_policy_names(entry.ids, "path") | _policy_names(entry.ids, "query")) - OTHER
    assert listed_params == handler_params, f"{method} {path}"
    assert _policy_names(entry.ids, "body") - OTHER == handler_body, f"{method} {path}"


@pytest.mark.parametrize(("method", "path", "route"), api_routes(), ids=lambda v: v if isinstance(v, str) else "")
def test_header_ids_have_a_team_dependency(method: str, path: str, route: APIRoute) -> None:
    entry = POLICY.lookup(method, path)
    assert entry is not None
    wants_team = bool(_policy_names(entry.ids, "header"))
    has_team = any(dep.call in {get_team, get_team_or_none} for dep in route.dependant.dependencies)
    assert wants_team == has_team, f"{method} {path}"


class Body(BaseModel):
    pipeline_ids: list[str]
    other: str = ""


def test_the_check_notices_a_handler_that_skips_authorization() -> None:
    def unchecked(corpus_id: str, body: Body, against: str | None = None) -> None:
        return None

    def checked(corpus_id: str, body: Body, against: str | None = None) -> None:
        authz.require_corpus(ctx, principal, corpus_id)  # type: ignore[name-defined]  # noqa: F821
        for pipeline_id in body.pipeline_ids:
            authz.require_pipeline(ctx, principal, pipeline_id)  # type: ignore[name-defined]  # noqa: F821
        if against:
            authz.require_pipeline(ctx, principal, against)  # type: ignore[name-defined]  # noqa: F821

    def half_checked(corpus_id: str, body: Body, against: str | None = None) -> None:
        authz.require_corpus(ctx, principal, corpus_id)  # type: ignore[name-defined]  # noqa: F821

    assert uncovered(unchecked) == {"corpus_id", "body.pipeline_ids", "against"}
    assert uncovered(half_checked) == {"body.pipeline_ids", "against"}
    assert uncovered(checked) == set()


def test_routes_that_take_a_corpus_scoped_id_answer_404_for_a_missing_one(client: TestClient) -> None:
    for path in ("/v1/corpora/nope/pipelines", "/v1/corpora/nope/documents", "/v1/corpora/nope/eval/datasets",
                 "/v1/documents/nope", "/v1/pipelines/nope", "/v1/chunks/nope", "/v1/eval/datasets/nope",
                 "/v1/eval/runs/nope", "/v1/node-runs?corpus_id=nope"):  # fmt: skip
        resp = client.get(path)
        assert resp.status_code == 404, path
        assert resp.json()["error"]["code"] == "not_found"
