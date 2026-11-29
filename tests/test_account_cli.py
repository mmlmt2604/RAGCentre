from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from ragcentre.cli import app as cli

PASSWORD = "correct-horse-battery-staple"


def test_account_init_and_duplicate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGCENTRE_DATA_DIR", str(tmp_path / "data"))
    runner = CliRunner()
    result = runner.invoke(cli, ["account", "init"], input=f"alice\n\n{PASSWORD}\n{PASSWORD}\nMain\n")
    assert result.exit_code == 0, result.output
    assert "Created account alice" in result.output

    dup = runner.invoke(cli, ["account", "init"], input=f"bob\n\n{PASSWORD}\n{PASSWORD}\nMain\n")
    assert dup.exit_code == 1
    assert "already exists" in dup.output


def test_account_reset_password_requires_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGCENTRE_DATA_DIR", str(tmp_path / "data"))
    result = CliRunner().invoke(cli, ["account", "reset-password"], input=f"{PASSWORD}\n{PASSWORD}\n")
    assert result.exit_code == 1
    assert "No account exists" in result.output


# ---- users, setup links and members from the command line -------------------------------------------


def _token(output: str) -> str:
    line = next(ln for ln in output.splitlines() if "/join/" in ln)
    return line.strip().rsplit("/join/", 1)[1]


def _serve_data_dir(data: Path) -> object:
    from fastapi.testclient import TestClient

    from ragcentre.api.app import create_app
    from ragcentre.context import open_context
    from ragcentre.settings import Settings

    ctx = open_context(Settings(data_dir=data, workers=0, discovery_urls="off"))
    return ctx, TestClient(create_app(ctx))


def test_create_user_prints_one_link_that_signs_them_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    monkeypatch.setenv("RAGCENTRE_DATA_DIR", str(data))
    monkeypatch.setenv("RAGCENTRE_URL", "https://rag.example.test/")
    runner = CliRunner()
    assert runner.invoke(cli, ["account", "init"], input=f"root\n\n{PASSWORD}\n{PASSWORD}\nMain\n").exit_code == 0

    made = runner.invoke(cli, ["account", "create-user", "ana", "--team", "main", "--role", "editor"])
    assert made.exit_code == 0, made.output
    assert "Created user ana" in made.output
    assert "https://rag.example.test/join/" in made.output
    token = _token(made.output)

    ctx, client = _serve_data_dir(data)  # type: ignore[misc]
    try:
        with client:  # type: ignore[attr-defined]
            info = client.get(f"/v1/auth/setup-link/{token}")  # type: ignore[attr-defined]
            assert info.json() == {"username": "ana", "team_name": "Main", "role": "editor"}
            done = client.post(f"/v1/auth/setup-link/{token}", json={"password": PASSWORD})  # type: ignore[attr-defined]
            assert done.status_code == 200
            assert client.get("/v1/auth/me").json()["memberships"][0]["role"] == "editor"  # type: ignore[attr-defined]
    finally:
        ctx.close()  # type: ignore[attr-defined]


def test_create_user_refuses_a_bad_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGCENTRE_DATA_DIR", str(tmp_path / "data"))
    runner = CliRunner()
    runner.invoke(cli, ["account", "init"], input=f"root\n\n{PASSWORD}\n{PASSWORD}\nMain\n")
    assert runner.invoke(cli, ["account", "create-user", "ana", "--team", "nope", "--role", "viewer"]).exit_code == 1
    assert runner.invoke(cli, ["account", "create-user", "ana", "--team", "main"]).exit_code == 1  # no role
    assert runner.invoke(cli, ["account", "create-user", "root"]).exit_code == 1  # taken
    assert "Created user" in runner.invoke(cli, ["account", "create-user", "ana"]).output


def test_setup_link_reissue_and_team_members(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    monkeypatch.setenv("RAGCENTRE_DATA_DIR", str(data))
    runner = CliRunner()
    runner.invoke(cli, ["account", "init"], input=f"root\n\n{PASSWORD}\n{PASSWORD}\nMain\n")
    first = _token(runner.invoke(cli, ["account", "create-user", "ana", "--team", "main", "--role", "owner"]).output)
    again = runner.invoke(cli, ["account", "setup-link", "ana"])
    assert again.exit_code == 0, again.output
    second = _token(again.output)
    assert second != first
    assert runner.invoke(cli, ["account", "setup-link", "ghost"]).exit_code == 1

    ctx, client = _serve_data_dir(data)  # type: ignore[misc]
    try:
        with client:  # type: ignore[attr-defined]
            assert client.get(f"/v1/auth/setup-link/{first}").status_code == 404  # type: ignore[attr-defined]
            assert client.post(f"/v1/auth/setup-link/{second}", json={"password": PASSWORD}).status_code == 200  # type: ignore[attr-defined]
    finally:
        ctx.close()  # type: ignore[attr-defined]

    listed = runner.invoke(cli, ["team", "members", "main"])
    assert listed.exit_code == 0, listed.output
    assert "ana" in listed.output and "owner" in listed.output
    assert runner.invoke(cli, ["team", "members", "nope"]).exit_code == 1
