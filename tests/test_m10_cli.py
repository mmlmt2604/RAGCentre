"""M10: the CLI against a real HTTP server, including every command of examples/quickstart.md."""

from __future__ import annotations

import glob
import json
import re
import shlex
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn
import yaml
from typer.testing import CliRunner

from ragcentre.api.app import create_app
from ragcentre.cli import app
from ragcentre.context import open_context
from ragcentre.settings import Settings
from ragcentre.teams import create_team
from ragcentre.testing.fakes import LLM_URL, FakeServices

PASSWORD = "correct-horse-battery-staple"
ROOT = Path(__file__).resolve().parent.parent
QUICKSTART = ROOT / "examples" / "quickstart.md"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def server(tmp_path: Path, fakes: FakeServices) -> Iterator[str]:
    """A real uvicorn server with workers, on a free port, with a fresh data directory."""
    settings = Settings(
        data_dir=tmp_path / "data",
        workers=2,
        idle_sleep_seconds=0.05,
        max_idle_sleep_seconds=0.1,
        egress_allow=("127.0.0.1", "embedder.test", "llm.test", "parser.test", "reranker.test", "chunker.test"),
    )
    ctx = open_context(settings, http_client_factory=fakes.client_factory)
    create_team(ctx.db, "main")
    ctx.start_workers(settings.workers)
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not srv.started:
        if time.monotonic() > deadline:  # pragma: no cover
            raise RuntimeError("server did not start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        thread.join(10)
        ctx.close()


def run(url: str, *args: str, input: str | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["--url", url, *args], input=input)
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result.exit_code, result.output


def ok(url: str, *args: str) -> str:
    code, out = run(url, *args)
    assert code == 0, f"ragcentre {' '.join(args)} exited {code}:\n{out}"
    return out


def quickstart_commands() -> list[str]:
    text = QUICKSTART.read_text(encoding="utf-8")
    blocks = re.findall(r"```sh\n(.*?)```", text, flags=re.S)
    lines = [line.strip() for block in blocks for line in block.splitlines()]
    return [line for line in lines if line.startswith("uv run ragcentre ")]


def create_quickstart_providers(server: str, team: str, files: list[str]) -> None:
    assert len(files) == 2, files
    with httpx.Client(base_url=f"{server}/v1") as http:
        login = http.post("/auth/login", json={"username": "tester", "password": PASSWORD})
        assert login.status_code == 200, login.text
        headers = {"X-RAGCentre-CSRF": login.json()["csrf"], "X-RAGCentre-Team-ID": team}
        for name in files:
            body = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
            created = http.post("/providers", json=body, headers=headers)
            assert created.status_code == 201, created.text
        listed = {p["name"] for p in http.get("/providers", headers=headers).json()["items"]}
        assert {"hash-256", "local-sqlite"} <= listed


def test_quickstart_verbatim(server: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Every `uv run ragcentre ...` line of the quickstart, in order (the server is the fixture's). The two
    steps the command line cannot do with a key (creating the providers) are made over the API as the web UI
    does, from the provider files the quickstart names."""
    monkeypatch.chdir(ROOT)  # the quickstart's paths are relative to the repository root
    monkeypatch.setenv("RAGCENTRE_DATA_DIR", str(tmp_path / "data"))
    text = QUICKSTART.read_text(encoding="utf-8")
    commands = quickstart_commands()
    assert commands[0] == "uv run ragcentre serve"
    key_line = re.search(r"\$\((uv run ragcentre account create-key [^|)]*)", text)
    team = re.search(r"^export RAGCENTRE_TEAM=(\S+)$", text, flags=re.M)
    assert key_line and team
    outputs: dict[str, str] = {}

    def argv_of(line: str) -> list[str]:
        expanded: list[str] = []
        for arg in shlex.split(line)[3:]:  # what the shell does with docs/customer/*.md
            expanded += sorted(glob.glob(arg)) if "*" in arg else [arg]
        return expanded

    for line in commands[1:]:
        if line.startswith("uv run ragcentre account init"):
            code, output = run(server, *argv_of(line), input="tester\n\n" + f"{PASSWORD}\n{PASSWORD}\n")
            assert code == 0, output
            created_key = ok(server, *argv_of(key_line.group(1).replace("YOUR_USERNAME", "tester")))
            monkeypatch.setenv("RAGCENTRE_API_KEY", created_key.strip().splitlines()[-1])
            monkeypatch.setenv("RAGCENTRE_TEAM", team.group(1))
            step_two = text.split("## 2.")[1].split("## 3.")[0]
            create_quickstart_providers(
                server, team.group(1), re.findall(r"`(examples/providers/[\w.-]+\.yaml)`", step_two)
            )
            continue
        outputs[line] = ok(server, *argv_of(line))

    def out(prefix: str) -> str:
        return next(v for k, v in outputs.items() if k.startswith(f"uv run ragcentre {prefix}"))

    assert out("docs add kestrel examples/quickstart/docs/customer").count(": added") == 4
    structure_plan = out("pipeline create kestrel -f examples/pipelines/structure.yaml --dry-run")
    assert re.search(r"^parse\s+parse\s+\w+\s+reused \(shared with fixed\)\s+0$", structure_plan, flags=re.M)
    assert "ready, 100% of 5 documents indexed" in out("pipeline status structure --watch")
    assert "warranty.md" in out('query kestrel "How long is the warranty on a carbon frame?" --top-k 3')
    staff = out('query kestrel "torque for the stem bolts"')
    assert "workshop-procedures.md" in staff and "warranty.md" not in staff
    report = out("eval run questions fixed structure --wait")
    assert "finished (48/48)" in report
    for row in ("hit_rate@3", "recall@10", "mrr", "latency p50 ms", "mean chunk chars"):
        assert row in report
    assert re.search(r"^recall@3 .*\*$", report, flags=re.M), report  # structure is significantly better


def test_json_output_and_idempotent_upload(server: str, tmp_path: Path) -> None:
    ok(server, "corpus", "create", "notes")
    doc = tmp_path / "note.md"
    doc.write_text("# Note\n\nHello world.\n", encoding="utf-8")
    first = json.loads(ok(server, "--json", "docs", "add", "notes", str(doc)))
    again = json.loads(ok(server, "--json", "docs", "add", "notes", str(doc)))
    assert first[0]["_created"] is True and again[0]["_created"] is False
    assert first[0]["id"] == again[0]["id"] and again[0]["revision"] == 1
    assert first[0]["external_id"] == "note.md"
    listed = json.loads(ok(server, "--json", "docs", "list", "notes"))
    assert [d["filename"] for d in listed] == ["note.md"]
    assert "exists, revision 1" in ok(server, "docs", "add", "notes", str(doc))


def test_metadata_is_typed_by_schema(server: str, tmp_path: Path) -> None:
    schema = tmp_path / "schema.yaml"
    schema.write_text("fields:\n  year: {type: int, default: 0}\n  public: {type: bool, default: false}\n")
    ok(server, "corpus", "create", "typed", "--schema", str(schema))
    doc = tmp_path / "a.txt"
    doc.write_text("text", encoding="utf-8")
    added = json.loads(ok(server, "--json", "docs", "add", "typed", str(doc), "-m", "year=2024", "-m", "public=yes"))
    assert added[0]["metadata"] == {"year": 2024, "public": True}
    code, out = run(server, "docs", "add", "typed", str(doc), "-m", "year=soon")
    assert code == 1 and "year must be a int" in out
    code, out = run(server, "docs", "add", "typed", str(doc), "-m", "colour=red")
    assert code == 1 and "Unknown metadata field 'colour'" in out


def test_errors_are_reported_with_problems(server: str, tmp_path: Path) -> None:
    ok(server, "corpus", "create", "c1")
    bad = tmp_path / "bad.yaml"
    good = (ROOT / "examples" / "pipelines" / "fixed.yaml").read_text(encoding="utf-8")
    bad.write_text(good.replace("provider: hash-256", "provider: nope"), encoding="utf-8")
    code, out = run(server, "pipeline", "create", "c1", "-f", str(bad), "--dry-run")
    assert code == 1 and "The pipeline is not valid" in out and "nope" in out
    code, out = run(server, "pipeline", "create", "c1", "-f", str(bad))
    assert code == 1 and "error: invalid_pipeline" in out and "  - embed: " in out
    code, out = run(server, "corpus", "activate", "missing", "x")
    assert code == 1 and "No corpus named or with id 'missing'" in out


def test_unreachable_server() -> None:
    code, out = run(f"http://127.0.0.1:{_free_port()}", "corpus", "list")
    assert code == 1 and "Could not reach RAGCentre" in out and "ragcentre serve" in out


def test_llm_provider_lifecycle(server: str, tmp_path: Path) -> None:
    spec = tmp_path / "llm.yaml"
    spec.write_text(
        f"name: local-chat\nkind: llm\ntype: openai_compatible\nconfig: {{base_url: {LLM_URL}, model: some-model}}\n"
    )
    assert "Created llm provider local-chat" in ok(server, "provider", "add", "-f", str(spec))
    assert "some-model" in ok(server, "provider", "test", "local-chat")
    patch = tmp_path / "settings.yaml"
    patch.write_text("timeout_seconds: 10\n")
    edited = json.loads(ok(server, "--json", "provider", "edit", "local-chat", "-f", str(patch)))
    assert edited["config"]["timeout_seconds"] == 10
    assert "Deleted provider local-chat" in ok(server, "provider", "delete", "local-chat")
    assert "local-chat" not in ok(server, "provider", "list")


def test_native_store_is_published_as_a_shared_provider(server: str, tmp_path: Path) -> None:
    spec = tmp_path / "redis.yaml"
    spec.write_text("name: shared-redis\nkind: vector_store\ntype: redis\nconfig: {url: 'redis://127.0.0.1:6379'}\n")
    code, out = run(server, "provider", "add", "-f", str(spec))
    assert code == 1 and "platform-published shared provider" in out
    code, out = run(server, "provider", "add", "-f", str(spec), "--enable-for", "main")
    assert code == 1 and "--enable-for needs --shared" in out
    code, out = run(server, "provider", "add", "-f", str(spec), "--shared", "--enable-for", "nope")
    assert code == 1 and "No team with slug or id 'nope'" in out
    assert "Published vector_store provider shared-redis" in ok(
        server, "provider", "add", "-f", str(spec), "--shared", "--enable-for", "main"
    )
    listed = json.loads(ok(server, "--json", "provider", "list"))
    assert next(p for p in listed if p["name"] == "shared-redis")["shared"] is True


def test_provider_secrets(server: str, tmp_path: Path) -> None:
    spec = tmp_path / "p.yaml"
    spec.write_text(
        "name: emb\nkind: embedder\ntype: openai_compatible\n"
        "config: {base_url: 'http://127.0.0.1:9', model: m}\nsecrets:\n  api_key: {env: RAGCENTRE_PROVIDER_SOME_KEY}\n"
    )
    ok(server, "provider", "add", "-f", str(spec))
    listed = json.loads(ok(server, "--json", "provider", "list"))
    emb = next(p for p in listed if p["name"] == "emb")
    assert emb["secrets"]["api_key"] == {"source": "env", "set": True, "env_var": "RAGCENTRE_PROVIDER_SOME_KEY"}
    inline = tmp_path / "inline.yaml"
    inline.write_text("name: e2\nkind: embedder\ntype: builtin_hash\nsecrets:\n  api_key: {value: sk-123}\n")
    code, out = run(server, "provider", "add", "-f", str(inline))
    assert code == 1 and "only environment references" in out
    code, out = run(server, "provider", "set-secret", "emb", "api_key")
    assert code == 1 and "exactly one of" in out
    # Stored secrets need RAGCENTRE_SECRET_KEY on the server; the API's refusal is shown.
    code, out = run(server, "provider", "set-secret", "emb", "api_key", "--value-stdin", input="sk-test\n")
    assert code == 1 and "secret_storage_disabled" in out
    assert "sk-test" not in out
    code, out = run(server, "provider", "test", "emb")
    assert code == 1 and "emb: FAILED" in out


def test_client_reads_the_api_key_variable_and_ignores_the_retired_token_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ragcentre.client import Client

    monkeypatch.setenv("RAGCENTRE_API_TOKEN", "retired")
    monkeypatch.delenv("RAGCENTRE_API_KEY", raising=False)
    with Client("http://x.test") as anonymous:
        assert "Authorization" not in anonymous._headers
    monkeypatch.setenv("RAGCENTRE_API_KEY", "rck_key")
    with Client("http://x.test") as keyed:
        assert keyed._headers["Authorization"] == "Bearer rck_key"
