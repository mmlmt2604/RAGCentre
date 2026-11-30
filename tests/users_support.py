"""Helpers for the multi-user tests: an app over a fresh data directory, a controllable clock, and callers.

A ``Caller`` is one browser (its own cookie jar) or one API key over the same app, so a test can sign several
people in at once and make each request as the person it is about.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ragcentre import timeutil
from ragcentre.api.app import create_app
from ragcentre.context import AppContext, open_context
from ragcentre.settings import Settings

PASSWORD = "correct-horse-battery-staple"
NEW_PASSWORD = "another-long-passphrase-here"
TEAM_HEADER = "X-RAGCentre-Team-ID"


class Clock:
    """A clock tests move by hand. Install it with :func:`install_clock`."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def install_clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(timeutil, "utcnow", clock)
    return clock


@dataclass
class Caller:
    """One signed-in browser, or one API key, calling the same app."""

    client: TestClient
    csrf: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    def request(self, method: str, path: str, *, team: str | None = None, **kwargs: Any) -> Any:
        headers = {**self.headers, **kwargs.pop("headers", {})}
        if self.csrf is not None and method in {"POST", "PUT", "PATCH", "DELETE"}:
            headers["X-RAGCentre-CSRF"] = self.csrf
        if team is not None:
            headers[TEAM_HEADER] = team
        return self.client.request(method, f"/v1{path}", headers=headers, **kwargs)

    def get(self, path: str, **kwargs: Any) -> Any:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> Any:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> Any:
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> Any:
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> Any:
        return self.request("DELETE", path, **kwargs)


@dataclass
class Env:
    ctx: AppContext
    app: FastAPI
    admin: Caller
    clock: Clock | None = None
    _clients: list[TestClient] = field(default_factory=list)

    def browser(self, **client_kwargs: Any) -> Caller:
        """A new anonymous browser: its own cookie jar, optionally its own socket address."""
        client = TestClient(self.app, **client_kwargs)
        self._clients.append(client)
        return Caller(client)

    def key(self, secret: str) -> Caller:
        return Caller(self.browser().client, headers={"Authorization": f"Bearer {secret}"})

    def login(self, username: str, password: str = PASSWORD, **client_kwargs: Any) -> Caller:
        caller = self.browser(**client_kwargs)
        response = caller.post("/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        caller.csrf = response.json()["csrf"]
        return caller

    def create_team(self, slug: str) -> dict[str, Any]:
        response = self.admin.post("/teams", json={"name": slug.upper(), "slug": slug})
        assert response.status_code == 201, response.text
        team: dict[str, Any] = response.json()
        return team

    def create_user(
        self, username: str, team: str | None = None, role: str | None = None, **extra: Any
    ) -> dict[str, Any]:
        """Create a user as the platform admin and return the response body (user and one-time link)."""
        body: dict[str, Any] = {"username": username, "display_name": username.title(), **extra}
        if team is not None:
            body.update(team_id=team, role=role)
        response = self.admin.post("/users", json=body)
        assert response.status_code == 201, response.text
        created: dict[str, Any] = response.json()
        return created

    def onboard(
        self, username: str, team: str | None = None, role: str | None = None, password: str = PASSWORD, **extra: Any
    ) -> Caller:
        """Create a user, redeem their setup link and return them signed in."""
        created = self.create_user(username, team, role, **extra)
        caller = self.browser()
        response = caller.post(f"/auth/setup-link/{created['setup_link']['token']}", json={"password": password})
        assert response.status_code == 200, response.text
        caller.csrf = response.json()["csrf"]
        return caller

    def advance(self, seconds: float) -> None:
        assert self.clock is not None, "open_env(clock=install_clock(monkeypatch)) to move time"
        self.clock.advance(seconds)

    def close(self) -> None:
        for client in self._clients:
            client.close()
        self.ctx.close()


@contextmanager
def open_env(
    tmp_path: Path,
    *,
    clock: Clock | None = None,
    http_client_factory: Any = None,
    team_name: str = "Root team",
    **settings: Any,
) -> Iterator[Env]:
    """An app on a fresh data directory with its first platform admin (``root``) signed in."""
    ctx = open_context(
        Settings(data_dir=tmp_path / "data", workers=0, discovery_urls="off", **settings),
        http_client_factory=http_client_factory,
    )
    app = create_app(ctx)
    env = Env(ctx, app, Caller(TestClient(app)), clock)
    env._clients.append(env.admin.client)
    try:
        response = env.admin.client.post(
            "/v1/auth/setup",
            json={"username": "root", "display_name": "Root", "password": PASSWORD, "team_name": team_name},
        )
        assert response.status_code == 201, response.text
        env.admin.csrf = response.json()["csrf"]
        yield env
    finally:
        env.close()


def database_bytes(env: Env) -> bytes:
    """The database file and its write-ahead log, for a search for what must never be stored."""
    env.ctx.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    data = b""
    for suffix in ("", "-wal"):
        path = env.ctx.settings.db_path.with_name(env.ctx.settings.db_path.name + suffix)
        if path.exists():
            data += path.read_bytes()
    return data


def audit_actions(env: Env, after: int = 0) -> list[tuple[str, str | None, str | None]]:
    """(action, team_id, outcome) of the audit rows written after row ``after``, oldest first."""
    rows = env.ctx.db.all("SELECT action, team_id, outcome FROM audit_events WHERE id > ? ORDER BY id", (after,))
    return [(r["action"], r["team_id"], r["outcome"]) for r in rows]


def last_audit(env: Env) -> int:
    return int(env.ctx.db.scalar("SELECT coalesce(MAX(id), 0) FROM audit_events"))
