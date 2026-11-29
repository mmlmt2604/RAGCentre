"""Helpers for the audit tests: a world of teams and principals, and ways to read the audit tables."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragcentre.api.app import create_app
from ragcentre.api.routers import auth as auth_router
from ragcentre.context import open_context
from ragcentre.settings import Settings
from ragcentre.testing.fakes import FakeServices
from teams_support import World, build_world
from test_m6_ingestion import _add_providers

PASSWORD = "Canary-Password-7f3a91c2-keep-out"
NEW_PASSWORD = "Canary-NewPassword-0b6d44e1-keep-out"
PROVIDER_SECRET = "sk-canary-provider-secret-5d1e0a"
QUERY = "canary query zebra-quokka-4417 about refunds"
DOCUMENT_TEXT = "canary-document-lantern-9921 is only in the file"


@pytest.fixture(scope="module")
def audit_world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    fakes = FakeServices()
    ctx = open_context(
        Settings(
            data_dir=tmp_path_factory.mktemp("audit"),
            workers=0,
            discovery_urls="off",
            secret_key="audit-test-secret-key-0123456789",
        ),
        http_client_factory=fakes.client_factory,
    )
    _add_providers(ctx)
    try:
        with TestClient(create_app(ctx)) as client:
            yield build_world(ctx, client)
    finally:
        ctx.close()


@pytest.fixture(autouse=True)
def fresh_audit_limits(audit_world: World) -> None:
    audit_world.ctx.audit.denied._events.clear()
    audit_world.ctx.audit.denied.dropped = 0
    auth_router._limiter._buckets.clear()


NEW = object()  # a target the call created, so its id is known only from the response
ID = re.compile(r"[0-9a-f-]{36}")


def mark(w: World) -> int:
    return int(w.ctx.db.scalar("SELECT coalesce(MAX(id), 0) FROM audit_events"))


def rows_after(w: World, after: int) -> list[dict[str, Any]]:
    return [dict(r) for r in w.ctx.db.all("SELECT * FROM audit_events WHERE id > ? ORDER BY id", (after,))]


def one_row(w: World, after: int) -> dict[str, Any]:
    rows = rows_after(w, after)
    assert len(rows) == 1, rows
    return rows[0]


def tables_text(w: World) -> str:
    """Every cell of both audit tables, as one string."""
    cells: list[str] = []
    for table in ("audit_events", "team_query_counts"):
        cells += [str(v) for r in w.ctx.db.all(f"SELECT * FROM {table}") for v in tuple(r)]
    return "\n".join(cells)


def database_bytes(w: World) -> bytes:
    w.ctx.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    data = b""
    for suffix in ("", "-wal"):
        path = w.ctx.settings.db_path.with_name(w.ctx.settings.db_path.name + suffix)
        if path.exists():
            data += path.read_bytes()
    return data
