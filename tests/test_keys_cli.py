"""The CLI identifies a team key, honors team selection and mints local keys for an explicit creator."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ragcentre import cli
from ragcentre.client import ApiError, Client
from ragcentre.timeutil import after
from test_teams_cli import _SharedTransport
from users_support import Env, open_env


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("RAGCENTRE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RAGCENTRE_DISCOVERY_URLS", "off")
    monkeypatch.delenv("RAGCENTRE_TEAM", raising=False)
    with open_env(tmp_path) as e:
        yield e


def test_local_key_command_requires_creator_team_and_role_and_prints_metadata(env: Env) -> None:
    team = env.create_team("a")
    member = env.onboard("viewer", team["id"], "viewer")
    runner = CliRunner()
    base = ["account", "create-key", "--creator", "viewer"]
    assert runner.invoke(cli.app, base).exit_code == 1
    assert runner.invoke(cli.app, [*base, "--team", "a", "--scope", "full"]).exit_code == 1
    assert runner.invoke(cli.app, [*base, "--team", "a", "--scope", "admin"]).exit_code == 1
    assert runner.invoke(cli.app, [*base, "--team", "a", "--expires-at", after(366 * 86400)]).exit_code == 1
    expiry = after(86400)
    result = runner.invoke(cli.app, ["--json", "--team", "a", *base, "--scope", "read", "--expires-at", expiry])
    assert result.exit_code == 0, result.output
    key = json.loads(result.output)
    assert key["name"] == "a-cli" and key["scope"] == "read" and key["team_id"] == team["id"]
    assert key["expires_at"] == expiry and key["created_by_user_id"] == member.get("/auth/me").json()["id"]
    assert env.key(key["key"]).get("/corpora").status_code == 200
    row = env.ctx.db.one("SELECT * FROM audit_events WHERE target_id = ?", (key["id"],))
    assert (row["action"], row["team_id"], row["key_creator_user_id"], row["key_scope"]) == (
        "key.create",
        team["id"],
        key["created_by_user_id"],
        "read",
    )
    assert key["key"] not in repr(dict(row))
    readable = runner.invoke(cli.app, [*base, "my-mcp", "--team", "a"])
    assert readable.exit_code == 0 and "team A (a)" in readable.output and "Creator viewer" in readable.output


def test_cli_and_library_identify_team_and_scope_and_use_team_env(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = env.create_team("a"), env.create_team("b")
    viewer = env.onboard("viewer", a["id"], "viewer")
    key = viewer.post("/keys", team="a", json={"name": "a-mcp", "scope": "read"}).json()
    monkeypatch.setenv("RAGCENTRE_API_KEY", key["key"])
    browser = env.browser().client
    monkeypatch.setattr(
        cli,
        "Client",
        lambda url=None, team=None: Client("http://testserver", http=_SharedTransport(browser), team=team),
    )
    runner = CliRunner()
    result = runner.invoke(cli.app, ["whoami"])
    assert result.exit_code == 0, result.output
    assert "Team A (a," in result.output and "Key a-mcp" in result.output
    assert "effective read (creator role viewer)" in result.output and "Expires" in result.output
    assert key["key"] not in result.output
    listed = runner.invoke(cli.app, ["--json", "team", "list"])
    assert listed.exit_code == 0
    assert [t["id"] for t in json.loads(listed.output)] == [a["id"]]
    assert b["id"] not in listed.output
    monkeypatch.setenv("RAGCENTRE_TEAM", "b")
    wrong = runner.invoke(cli.app, ["whoami"])
    assert wrong.exit_code == 1 and "team_conflict" in wrong.output
    correct = runner.invoke(cli.app, ["--team", "a", "--json", "whoami"])
    assert correct.exit_code == 0 and json.loads(correct.output)["team_id"] == a["id"]
    with (
        Client("http://testserver", http=_SharedTransport(browser)) as api,
        pytest.raises(ApiError, match="team_conflict"),
    ):
        api.whoami()
    with Client("http://testserver", http=_SharedTransport(browser), team="a") as api:
        assert api.whoami()["key_name"] == "a-mcp"


def test_key_command_refuses_archived_teams(env: Env) -> None:
    team = env.create_team("a")
    assert env.admin.patch(f"/teams/{team['id']}", json={"status": "archived"}).status_code == 200
    result = CliRunner().invoke(cli.app, ["account", "create-key", "--creator", "root", "--team", "a"])
    assert result.exit_code == 1 and "archived" in result.output
