"""The CLI's team handling: ``--team``, ``RAGCENTRE_TEAM``, ``team`` commands and ``account init``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from ragcentre import cli
from ragcentre.client import Client
from ragcentre.context import open_context
from ragcentre.settings import Settings

PASSWORD = "correct-horse-battery-staple"
HEADER = "X-RAGCentre-Team-ID"


def _team(client: TestClient, name: str, slug: str | None = None) -> dict[str, Any]:
    resp = client.post("/v1/teams", json={"name": name, **({"slug": slug} if slug else {})})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _corpus(client: TestClient, name: str, team: str | None = None) -> Any:
    return client.post("/v1/corpora", json={"name": name}, headers={HEADER: team} if team else {})


def test_account_init_asks_for_the_team_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGCENTRE_DATA_DIR", str(tmp_path / "data"))
    result = CliRunner().invoke(cli.app, ["account", "init"], input=f"alice\n\n{PASSWORD}\n{PASSWORD}\nSupport\n")
    assert result.exit_code == 0, result.output
    reopened = open_context(Settings(data_dir=tmp_path / "data"))
    try:
        assert [r["slug"] for r in reopened.db.all("SELECT slug FROM teams")] == ["support"]
    finally:
        reopened.close()


# ---- CLI -------------------------------------------------------------------------------------------


class _SharedTransport:
    """The in-process app as an HTTP transport that survives each command closing its client."""

    def __init__(self, app_client: TestClient) -> None:
        self.request = app_client.request

    def close(self) -> None:
        return None


@pytest.fixture
def cli_api(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The CLI's own ``Client`` construction, with its transport pointed at the in-process app."""
    monkeypatch.setattr(
        cli,
        "Client",
        lambda url=None, team=None: Client("http://testserver", http=_SharedTransport(client), team=team),  # type: ignore[arg-type]
    )
    monkeypatch.delenv("RAGCENTRE_TEAM", raising=False)
    return client


def _run(*args: str, env: dict[str, str] | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(cli.app, ["--json", *args], env=env)
    return result.exit_code, result.output


def test_cli_team_create_and_list(cli_api: TestClient) -> None:
    code, out = _run("team", "create", "Team B", "--slug", "b")
    assert code == 0, out
    code, out = _run("team", "list")
    assert code == 0
    assert '"slug": "b"' in out and '"slug": "main"' in out


def test_cli_resolves_a_corpus_by_name_in_the_team_given_with_flag_or_env(cli_api: TestClient) -> None:
    b = _team(cli_api, "Team B", "b")
    ids = {slug: _corpus(cli_api, "docs", slug).json()["id"] for slug in ("main", "b")}
    for slug in ("main", "b"):
        code, out = _run("--team", slug, "corpus", "list")
        assert code == 0 and ids[slug] in out and ids["main" if slug == "b" else "b"] not in out
    with Client("http://testserver", http=_SharedTransport(cli_api), team="b") as api:  # type: ignore[arg-type]
        assert api.corpus("docs")["id"] == ids["b"]
    with Client("http://testserver", http=_SharedTransport(cli_api), team=b["id"]) as api:  # type: ignore[arg-type]
        assert api.corpus("docs")["id"] == ids["b"]
        assert api.corpus(ids["main"])["id"] == ids["main"]  # an id works across teams
    code, out = _run("corpus", "list", env={"RAGCENTRE_TEAM": "b"})
    assert code == 0 and ids["b"] in out and ids["main"] not in out
    code, out = _run("--team", "main", "corpus", "list", env={"RAGCENTRE_TEAM": "b"})
    assert ids["main"] in out and ids["b"] not in out  # the flag wins


def test_cli_without_a_team_lists_the_choices_when_several_exist(cli_api: TestClient) -> None:
    _team(cli_api, "Team B", "b")
    result = CliRunner().invoke(cli.app, ["corpus", "list"])
    assert result.exit_code == 1
    assert "team_required" in result.output
    assert "b (Team B)" in result.output and "main (main)" in result.output
