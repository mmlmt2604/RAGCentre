from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient


def test_http_providers_reject_unix_socket_urls(client: TestClient, tmp_path: Path) -> None:
    created = client.post(
        "/v1/providers",
        json={
            "name": "bad-http-socket",
            "kind": "embedder",
            "type": "openai_compatible",
            "config": {"base_url": f"unix://{tmp_path / 'parser.sock'}", "model": "example"},
        },
    )
    assert created.status_code == 422, created.text
