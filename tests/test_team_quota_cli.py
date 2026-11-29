"""``ragcentre team limits`` and ``ragcentre team budget`` work on the data directory and are audited."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ragcentre import cli, quotas
from ragcentre.context import AppContext, open_context
from ragcentre.settings import Settings
from ragcentre.teams import create_team


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "data"
    monkeypatch.setenv("RAGCENTRE_DATA_DIR", str(path))
    monkeypatch.setenv("RAGCENTRE_DISCOVERY_URLS", "off")
    monkeypatch.delenv("RAGCENTRE_TEAM_INGEST_CONCURRENCY", raising=False)
    ctx = open_context(Settings(data_dir=path, workers=0, discovery_urls="off"))
    create_team(ctx.db, "Alpha", "alpha")
    ctx.providers.create("shared-hash", "embedder", "builtin_hash", {}, shared=True)
    ctx.providers.create("alpha-own", "embedder", "builtin_hash", {}, team_id=ctx.db.scalar("SELECT id FROM teams"))
    ctx.close()
    yield path


def reopen(path: Path) -> AppContext:
    return open_context(Settings(data_dir=path, workers=0, discovery_urls="off"))


def run(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(cli.app, list(args))
    return result.exit_code, result.output


def test_limits_set_show_pause_and_return_to_the_default(data: Path) -> None:
    code, out = run("--json", "team", "limits", "alpha", "--ingest-concurrency", "3")
    assert code == 0, out
    assert json.loads(out)["ingest_concurrency"] == 3 and json.loads(out)["paused"] is False
    code, out = run("--json", "team", "limits", "alpha", "--ingest-concurrency", "0")
    assert json.loads(out)["paused"] is True
    code, out = run("team", "limits", "alpha")
    assert code == 0 and "paused" in out
    code, out = run("--json", "team", "limits", "alpha", "--default")
    assert json.loads(out)["ingest_concurrency"] is None and json.loads(out)["effective_ingest_concurrency"] is None
    ctx = reopen(data)
    try:
        rows = ctx.db.all("SELECT action, target_type, outcome FROM audit_events WHERE action = 'team.limits_set'")
        assert len(rows) == 3 and {tuple(r) for r in rows} == {("team.limits_set", "team", "ok")}
    finally:
        ctx.close()


def test_limits_refuse_bad_input(data: Path) -> None:
    assert run("team", "limits", "nope", "--ingest-concurrency", "1")[0] == 1
    assert run("team", "limits", "alpha", "--ingest-concurrency", "-1")[0] != 0
    assert run("team", "limits", "alpha", "--ingest-concurrency", "1", "--default")[0] == 1


def test_budget_set_show_and_lift(data: Path) -> None:
    code, out = run("--json", "team", "budget", "alpha", "shared-hash", "--daily-tokens", "12345")
    assert code == 0, out
    assert json.loads(out)["daily_token_budget"] == 12345 and json.loads(out)["provider_name"] == "shared-hash"
    ctx = reopen(data)
    try:
        team_id = str(ctx.db.scalar("SELECT id FROM teams"))
        provider = quotas.find_shared_provider(ctx.db, "shared-hash")
        assert provider is not None
        quotas.charge(ctx.db, team_id, provider["id"], 40)
        row = ctx.db.one("SELECT action, target_type, team_id FROM audit_events WHERE action = 'team.budget_set'")
        assert tuple(row) == ("team.budget_set", "provider", team_id)
    finally:
        ctx.close()
    code, out = run("team", "budget", "alpha", "shared-hash")
    assert code == 0 and "12345 tokens a day" in out and "used today 40" in out
    code, out = run("--json", "team", "budget", "alpha", "shared-hash", "--unlimited")
    assert json.loads(out)["daily_token_budget"] is None


def test_budget_refuses_unknown_names_and_team_owned_providers(data: Path) -> None:
    assert run("team", "budget", "nope", "shared-hash", "--daily-tokens", "1")[0] == 1
    assert run("team", "budget", "alpha", "missing", "--daily-tokens", "1")[0] == 1
    assert run("team", "budget", "alpha", "alpha-own", "--daily-tokens", "1")[0] == 1  # not a shared provider
    assert run("team", "budget", "alpha", "shared-hash", "--daily-tokens", "1", "--unlimited")[0] == 1
